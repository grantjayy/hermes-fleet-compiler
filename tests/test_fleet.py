import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from importlib.machinery import SourceFileLoader
from io import StringIO
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).parents[1] / "bin" / "fleet"
FIXTURES = Path(__file__).parent / "fixtures"
spec = importlib.util.spec_from_loader("fleet", SourceFileLoader("fleet", str(SCRIPT)))
fleet = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(fleet)


def git_in(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def init_repo(repo: Path) -> None:
    git_in(repo, "init", "-q", "-b", "main")
    git_in(repo, "config", "user.name", "Fleet Test")
    git_in(repo, "config", "user.email", "fleet@example.invalid")


class FleetTestCase(unittest.TestCase):
    """A copy of tests/fixtures/basic as the configuration repository and an empty Hermes home."""

    def setUp(self):
        for attribute in ["REPO", "HERMES", "MANAGED_DIR", "MANIFEST", "CLAUDE_HOME"]:
            self.addCleanup(setattr, fleet, attribute, getattr(fleet, attribute))
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        shutil.copytree(FIXTURES / "basic", self.repo)
        self.hermes = self.root / "hermes"
        (self.hermes / "profiles" / "p").mkdir(parents=True)
        (self.hermes / "profiles" / "p" / "SOUL.md").write_text("existing soul\n")
        (self.hermes / "profiles" / "p" / "config.yaml").write_text("local: true\n")
        fleet.REPO = self.repo
        fleet.HERMES = self.hermes
        fleet.MANAGED_DIR = self.root / "etc"
        fleet.MANIFEST = self.hermes / "fleet-manifest.json"
        fleet.CLAUDE_HOME = self.root / "claude-home"

    def edit_fleet(self, change) -> dict:
        spec = fleet.load(self.repo / "fleet.yaml")
        change(spec)
        (self.repo / "fleet.yaml").write_text(fleet.yaml.safe_dump(spec))
        return spec


class MachineDetectionTests(FleetTestCase):
    def test_hostname_fallback_when_scutil_missing_or_failed(self):
        for failure in [FileNotFoundError("scutil"), subprocess.CompletedProcess([], 1, "wrong\n")]:
            with self.subTest(failure=failure):
                with patch.dict(os.environ, {}, clear=True), patch.object(fleet.subprocess, "run") as run, patch.object(fleet.socket, "gethostname", return_value="test"):
                    if isinstance(failure, Exception):
                        run.side_effect = failure
                    else:
                        run.return_value = failure
                    self.assertEqual("machine", fleet.machine())

    def test_machine_override_precedes_host_detection(self):
        with patch.dict(os.environ, {"HERMES_FLEET_MACHINE": "machine"}), patch.object(fleet.subprocess, "run") as run, patch.object(fleet.socket, "gethostname") as hostname:
            self.assertEqual("machine", fleet.machine())
            run.assert_not_called()
            hostname.assert_not_called()

    def test_unknown_machine_override_fails_without_host_fallback(self):
        for override in ["unknown", ""]:
            with self.subTest(override=override), patch.dict(os.environ, {"HERMES_FLEET_MACHINE": override}), patch.object(fleet.subprocess, "run") as run:
                with self.assertRaisesRegex(RuntimeError, "HERMES_FLEET_MACHINE"):
                    fleet.machine()
                run.assert_not_called()

    def test_scutil_precedes_socket_hostname(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(fleet.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "test\n")), patch.object(fleet.socket, "gethostname") as hostname:
            self.assertEqual("machine", fleet.machine())
            hostname.assert_not_called()

    def test_localhost_is_never_matched_implicitly(self):
        self.edit_fleet(lambda spec: spec["machines"]["machine"].update(hostnames=["localhost"]))
        with patch.dict(os.environ, {}, clear=True), patch.object(fleet.subprocess, "run", side_effect=FileNotFoundError("scutil")), patch.object(fleet.socket, "gethostname", return_value="localhost"):
            with self.assertRaisesRegex(RuntimeError, "localhost"):
                fleet.machine()


class CompileTests(FleetTestCase):
    def test_profile_precedence_and_provenance(self):
        compiled = fleet.profile_config("machine", "p")
        self.assertIs(False, compiled.values["router"])
        self.assertEqual(["profile"], compiled.values["items"])
        self.assertEqual("profile", compiled.sources["router"])
        self.assertEqual("machine", compiled.sources["nested.machine"])

    def test_machine_value_is_not_shared_between_profiles(self):
        (self.repo / "profiles" / "machine" / "q.yaml").write_text("router: true\nitems: [q]\n")
        compiled = fleet.profile_config("machine", "q")
        self.assertIs(True, compiled.values["router"])
        self.assertEqual(["q"], compiled.values["items"])
        self.assertIs(False, fleet.profile_config("machine", "p").values["router"])

    def test_dict_insertion_tracks_leaf_provenance_and_replacement_clears_descendants(self):
        compiled = fleet.profile_config("machine", "p")
        self.assertEqual("profile", compiled.sources["nested.profile"])
        (self.repo / "profiles" / "machine" / "p.yaml").write_text("nested: null\n")
        compiled = fleet.profile_config("machine", "p")
        self.assertIsNone(compiled.values["nested"])
        self.assertEqual("profile", compiled.sources["nested"])
        self.assertNotIn("nested.profile", compiled.sources)
        self.assertNotIn("nested.machine", compiled.sources)

    def test_inherit_shared_false_preserves_other_layers(self):
        self.edit_fleet(lambda spec: spec["machines"]["machine"].update(inherit_shared=False))
        compiled = fleet.profile_config("machine", "p")
        self.assertNotIn("source", compiled.values["nested"])
        self.assertTrue(compiled.values["nested"]["machine"])
        self.assertTrue(compiled.values["nested"]["profile"])

    def test_named_layer_merges_after_shared_and_before_machine_and_profile(self):
        (self.repo / "shared" / "laptops.yaml").write_text("nested:\n  source: laptops\n  laptop: true\nrouter: laptops\n")
        self.assertNotIn("laptop", fleet.profile_config("machine", "p").values["nested"])
        self.edit_fleet(lambda spec: spec["machines"]["machine"].update(layers=["laptops"]))
        compiled = fleet.profile_config("machine", "p")
        self.assertEqual("laptops", compiled.values["nested"]["source"])
        self.assertTrue(compiled.values["nested"]["laptop"])
        self.assertEqual("laptops", compiled.sources["nested.source"])
        self.assertIs(False, compiled.values["router"])

    def test_several_layers_merge_in_listed_order(self):
        (self.repo / "shared" / "team.yaml").write_text("color: team\nteam: true\n")
        (self.repo / "shared" / "laptops.yaml").write_text("color: laptops\n")
        self.edit_fleet(lambda spec: spec["machines"]["machine"].update(layers=["team", "laptops"]))
        compiled = fleet.profile_config("machine", "p")
        self.assertEqual("laptops", compiled.values["color"])
        self.assertEqual("laptops", compiled.sources["color"])
        self.assertEqual("team", compiled.sources["team"])

    def test_layer_must_name_a_file_in_shared(self):
        for layer, error in [("../profiles/machine/p", "unknown shared layer"), (".hidden", "unknown shared layer"), ("absent", "missing shared layer")]:
            with self.subTest(layer=layer):
                self.edit_fleet(lambda spec: spec["machines"]["machine"].update(layers=[layer]))
                with self.assertRaisesRegex(RuntimeError, error):
                    fleet.profile_config("machine", "p")

    def test_missing_profile_refuses(self):
        with self.assertRaisesRegex(RuntimeError, "missing profile source"):
            fleet.profile_config("machine", "missing")

    def test_default_header_names_the_source_files(self):
        self.assertTrue(fleet.config_text("machine", "p").startswith(
            "# Generated by bin/fleet for machine/p. Edit shared/config.yaml, shared/machines/machine.yaml, or profiles/machine/p.yaml.\ncredentials:\n"
        ))

    def test_header_from_fleet_yaml_replaces_the_default(self):
        self.edit_fleet(lambda spec: spec.update(header="# Built for {machine}/{profile} by our fleet."))
        self.assertTrue(fleet.config_text("machine", "p").startswith("# Built for machine/p by our fleet.\ncredentials:\n"))

    def test_header_must_be_one_comment_line_with_known_placeholders(self):
        for header in ["Built for {machine}", "# one\n# two", "# one\r# two", "# {host}", 7, None]:
            with self.subTest(header=header):
                self.edit_fleet(lambda spec: spec.update(header=header))
                with self.assertRaisesRegex(RuntimeError, "header"):
                    fleet.config_text("machine", "p")


class SoulTests(FleetTestCase):
    def test_soul_list_order_alias_override_and_render_bytes(self):
        frags = self.repo / "souls" / "fragments"
        (frags / "z.md").write_text("\nHi {{ name }}.\n\n")
        (frags / "a.md").write_text("\nBye.\n")
        self.edit_fleet(lambda spec: spec["machines"]["machine"].update(vars={"name": "Ada"}))
        lists = self.repo / "souls" / "souls.yaml"
        lists.write_text("machine: [a]\nmachine/p: first\nfirst: second\nsecond: [z, a]\n")
        soul = self.hermes / "profiles" / "p" / "SOUL.md"
        self.assertEqual(b"Hi Ada.\n\nBye.\n", fleet.targets("machine")[soul].encode())
        lists.write_text("machine: [a]\n")
        self.assertEqual("Bye.\n", fleet.targets("machine")[soul])

    def test_bad_soul_entries_fail_clearly(self):
        lists = self.repo / "souls" / "souls.yaml"
        for text, error in [
            ("machine: missing\n", "unknown SOUL alias"),
            ("machine: other\nother: machine\n", "SOUL alias cycle"),
            ("machine: [missing]\n", "unknown SOUL fragment"),
            ("other: [00-base]\n", "no SOUL entry.*machine/p"),
        ]:
            with self.subTest(text=text):
                lists.write_text(text)
                with self.assertRaisesRegex(RuntimeError, error):
                    fleet.targets("machine")

    def test_syncthing_conflict_copy_refuses_soul_build(self):
        frags = self.repo / "souls" / "fragments"
        (frags / "01-a.md").write_text("a\n")
        (frags / "01-a.sync-conflict-20261009-120000-ABCDEFG.md").write_text("b\n")
        with self.assertRaisesRegex(RuntimeError, "sync-conflict"):
            fleet.targets("machine")

    def test_missing_fragment_refuses_soul_build(self):
        (self.repo / "souls" / "fragments" / "00-base.md").unlink()
        with self.assertRaisesRegex(RuntimeError, "unknown SOUL fragment"):
            fleet.targets("machine")

    def test_machine_flags_keep_external_soul_and_skip_claude(self):
        def change(spec):
            spec["claude_code"] = {"version": "2.1.284"}
            spec["machines"]["machine"].update(render_souls=False, claude_code=False)
            del spec["machines"]["machine"]["vars"]

        self.edit_fleet(change)
        home = self.hermes / "profiles" / "p"
        soul = home / "SOUL.md"
        soul.unlink()
        external = self.root / "external-soul"
        external.write_text("owned elsewhere\n")
        soul.symlink_to(external)
        (self.repo / "souls" / "fragments" / "bad.md").write_text("{{ undefined }}")
        self.assertEqual({home / "config.yaml"}, set(fleet.targets("machine")))
        self.assertEqual([], fleet.claude_actions("machine"))
        fleet.adopt("machine", explicit=True)
        fleet.build(True, "machine")
        self.assertTrue(soul.is_symlink())
        self.assertEqual("owned elsewhere\n", external.read_text())

    def test_own_soul_profile_gets_config_but_keeps_its_soul(self):
        self.edit_fleet(lambda spec: spec["machines"]["machine"].update(own_soul=["p"]))
        compiled_targets = fleet.targets("machine")
        home = self.hermes / "profiles" / "p"
        self.assertIn(home / "config.yaml", compiled_targets)
        self.assertNotIn(home / "SOUL.md", compiled_targets)

    def test_missing_profile_home_is_skipped_but_source_is_required(self):
        (self.repo / "profiles" / "machine" / "q.yaml").write_text("router: true\n")
        self.edit_fleet(lambda spec: spec["machines"]["machine"].update(profiles=["p", "q"]))
        compiled_targets = fleet.targets("machine")
        self.assertTrue(all("/q/" not in str(path) for path in compiled_targets))
        (self.repo / "profiles" / "machine" / "q.yaml").unlink()
        with self.assertRaisesRegex(RuntimeError, "missing profile source"):
            fleet.targets("machine")

    def test_validate_all_machines_without_homes_and_respect_soul_flags(self):
        spec = self.edit_fleet(lambda spec: spec["machines"].update(absent={"profiles": ["q"], "render_souls": False}))
        folder = self.repo / "profiles" / "absent"
        folder.mkdir()
        (folder / "q.yaml").write_text("value: 1\n")
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        fleet.validate()
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        spec["machines"]["absent"]["render_souls"] = True
        (self.repo / "fleet.yaml").write_text(fleet.yaml.safe_dump(spec))
        with self.assertRaisesRegex(RuntimeError, "no SOUL entry.*absent/q"):
            fleet.validate()
        spec["machines"]["absent"]["own_soul"] = ["q"]
        (self.repo / "fleet.yaml").write_text(fleet.yaml.safe_dump(spec))
        fleet.validate()
        (folder / "q.yaml").unlink()
        with self.assertRaisesRegex(RuntimeError, "missing profile source"):
            fleet.validate()


class ExplainTests(FleetTestCase):
    def test_explain_uses_local_machine_and_leaf_source(self):
        output = StringIO()
        with patch.object(fleet, "machine", return_value="machine"), redirect_stdout(output):
            self.assertEqual(0, fleet.main(["explain", "p", "nested.machine"]))
        self.assertIn("source: machine", output.getvalue())

    def test_explain_refuses_mappings_and_redacts_sensitive_leaf(self):
        with self.assertRaisesRegex(RuntimeError, "nonleaf"):
            fleet.explain("machine", "p", "credentials")
        output = StringIO()
        with redirect_stdout(output):
            fleet.explain("machine", "p", "credentials.token")
        self.assertIn("value: [redacted]", output.getvalue())
        self.assertNotIn("super-secret", output.getvalue())


class BuildTests(FleetTestCase):
    def test_adoption_drift_and_repeat_build(self):
        target = self.hermes / "profiles" / "p" / "config.yaml"
        target.write_text("local: true\n")
        self.assertNotEqual(0, fleet.adopt("machine"))
        fleet.adopt("machine", explicit=True)
        fleet.build(True, "machine")
        first_mtime = target.stat().st_mtime_ns
        fleet.build(True, "machine")
        self.assertEqual(first_mtime, target.stat().st_mtime_ns)
        target.write_text("changed: true\n")
        with self.assertRaisesRegex(RuntimeError, "config.yaml"):
            fleet.build(True, "machine")

    def test_yaml_resave_with_same_values_is_not_drift(self):
        target = self.hermes / "profiles" / "p" / "config.yaml"
        fleet.adopt("machine", explicit=True)
        fleet.build(True, "machine")
        planned = target.read_text()
        # Hermes save_config re-serializes the file in its own layout without changing values.
        target.write_text(fleet.yaml.dump(fleet.yaml.safe_load(planned), indent=4, sort_keys=False))
        self.assertNotEqual(planned, target.read_text())
        fleet.build(True, "machine")
        self.assertEqual(planned, target.read_text())

    def test_yaml_value_change_is_still_drift(self):
        target = self.hermes / "profiles" / "p" / "config.yaml"
        fleet.adopt("machine", explicit=True)
        fleet.build(True, "machine")
        data = fleet.yaml.safe_load(target.read_text())
        data["live_only"] = "install"
        target.write_text(fleet.yaml.safe_dump(data))
        with self.assertRaisesRegex(RuntimeError, "refused local drift"):
            fleet.build(True, "machine")

    def test_raw_byte_manifest_is_accepted(self):
        target = self.hermes / "profiles" / "p" / "config.yaml"
        fleet.adopt("machine", explicit=True)
        manifest = fleet.read_manifest()
        manifest[str(target)] = fleet.raw_digest(target)
        fleet.write_manifest(manifest)
        fleet.build(True, "machine")
        self.assertEqual(fleet.digest(target), fleet.read_manifest()[str(target)])

    def test_check_and_missing_manifest_do_not_mutate(self):
        before = sorted(self.hermes.rglob("*"))
        with self.assertRaisesRegex(RuntimeError, "adoption manifest"):
            fleet.build(False, "machine")
        self.assertEqual(before, sorted(self.hermes.rglob("*")))

    def test_dry_run_after_adoption_preserves_bytes_and_manifest(self):
        fleet.adopt("machine", explicit=True)
        before = {path: path.read_bytes() for path in self.hermes.rglob("*") if path.is_file()}
        manifest = fleet.MANIFEST.read_bytes()
        (self.repo / "profiles" / "machine" / "p.yaml").write_text("router: true\n")
        fleet.build(False, "machine")
        self.assertEqual(manifest, fleet.MANIFEST.read_bytes())
        self.assertEqual(before, {path: path.read_bytes() for path in before})

    def test_drift_on_one_output_prevents_all_writes(self):
        fleet.adopt("machine", explicit=True)
        soul = self.hermes / "profiles" / "p" / "SOUL.md"
        config = self.hermes / "profiles" / "p" / "config.yaml"
        old_config = config.read_bytes()
        soul.write_text("locally changed\n")
        (self.repo / "profiles" / "machine" / "p.yaml").write_text("router: true\n")
        with self.assertRaisesRegex(RuntimeError, "SOUL.md"):
            fleet.build(True, "machine")
        self.assertEqual(old_config, config.read_bytes())

    def test_partial_write_updates_manifest_and_retry_needs_no_adopt(self):
        fleet.adopt("machine", explicit=True)
        (self.repo / "profiles" / "machine" / "p.yaml").write_text("router: true\n")
        original_replace = Path.replace
        calls = 0

        def fail_second(path, target):
            nonlocal calls
            if path.name.endswith("fleet-tmp"):
                calls += 1
                if calls == 2:
                    raise OSError("injected failure")
            return original_replace(path, target)

        with patch.object(Path, "replace", fail_second):
            with self.assertRaisesRegex(OSError, "injected failure"):
                fleet.build(True, "machine")
        fleet.build(True, "machine")

    def test_link_replaced_without_touching_target_and_modes_preserved(self):
        home = self.hermes / "profiles" / "p"
        soul = home / "SOUL.md"
        external = self.root / "external"
        external.write_text("\n")
        external.chmod(0o600)
        soul.unlink()
        soul.symlink_to(external)
        config = home / "config.yaml"
        config.chmod(0o640)
        fleet.adopt("machine", explicit=True)
        fleet.build(True, "machine")
        self.assertFalse(soul.is_symlink())
        self.assertEqual(0o644, soul.stat().st_mode & 0o777)
        self.assertEqual(0o640, config.stat().st_mode & 0o777)
        self.assertEqual(b"\n", external.read_bytes())
        self.assertEqual(0o600, external.stat().st_mode & 0o777)
        self.assertEqual(fleet.digest(soul), fleet.read_manifest()[str(soul)])

    def test_link_target_drift_still_refused(self):
        soul = self.hermes / "profiles" / "p" / "SOUL.md"
        external = self.root / "external"
        external.write_bytes(soul.read_bytes())
        soul.unlink()
        soul.symlink_to(external)
        fleet.adopt("machine", explicit=True)
        external.write_text("local drift")
        with self.assertRaisesRegex(RuntimeError, "local drift"):
            fleet.build(True, "machine")
        self.assertTrue(soul.is_symlink())

    def test_nonempty_managed_overlay_refuses(self):
        self.assertEqual(0, fleet.adopt("machine", explicit=True))
        fleet.MANAGED_DIR.mkdir()
        (fleet.MANAGED_DIR / "config.yaml").write_text("overlay: true\n")
        with self.assertRaisesRegex(RuntimeError, "managed overlay"):
            fleet.build(False, "machine")

    def test_preflight_refuses_deleted_output(self):
        self.assertEqual(0, fleet.adopt("machine", explicit=True))
        (self.hermes / "profiles" / "p" / "config.yaml").unlink()
        with self.assertRaisesRegex(RuntimeError, "missing generated output"):
            fleet.build(False, "machine")

    def test_preflight_refuses_existing_untracked_output(self):
        self.assertEqual(0, fleet.adopt("machine", explicit=True))
        target = self.hermes / "profiles" / "p" / "config.yaml"
        manifest = fleet.read_manifest()
        del manifest[str(target)]
        fleet.MANIFEST.write_text(json.dumps(manifest))
        target.write_text("untracked: true\n")
        with self.assertRaisesRegex(RuntimeError, "unmanaged or missing generated output"):
            fleet.build(False, "machine")

    def test_safe_build_rolls_back_and_never_pulls(self):
        fleet.adopt("machine", explicit=True)
        before = {p: (p.read_bytes(), p.stat().st_mode) for p in fleet.targets("machine")}
        before[fleet.MANIFEST] = (fleet.MANIFEST.read_bytes(), fleet.MANIFEST.stat().st_mode)
        replace = Path.replace

        def fail_config(path, target):
            if path.name == ".config.yaml.fleet-tmp":
                raise OSError("injected safe-build failure")
            return replace(path, target)

        with patch.object(fleet, "machine", return_value="machine"), patch.object(fleet, "git") as git, patch.object(Path, "replace", fail_config):
            with self.assertRaisesRegex(OSError, "injected safe-build"):
                fleet.main(["safe-build"])
        git.assert_not_called()
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mode) for p in before})
        self.assertEqual([], list(self.hermes.rglob("*.fleet-tmp")))

    def test_pull_build_pulls_only_and_builds_after_pull(self):
        fleet.adopt("machine", explicit=True)
        with patch.object(fleet, "git") as git, patch.object(fleet, "machine", return_value="machine"):
            self.assertEqual(0, fleet.main(["pull-build"]))
        git.assert_called_once_with("pull", "--ff-only")
        self.assertEqual(fleet.config_text("machine", "p"), (self.hermes / "profiles" / "p" / "config.yaml").read_text())

    def test_pull_build_failure_preserves_outputs_and_manifest(self):
        fleet.adopt("machine", explicit=True)
        before = {path: path.read_bytes() for path in fleet.targets("machine")}
        before[fleet.MANIFEST] = fleet.MANIFEST.read_bytes()
        with patch.object(fleet, "git", side_effect=subprocess.CalledProcessError(1, ["git", "pull"])), patch.object(fleet, "machine", return_value="machine"):
            with self.assertRaises(subprocess.CalledProcessError):
                fleet.main(["pull-build"])
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        original_replace = Path.replace
        calls = 0

        def fail_second(path, target):
            nonlocal calls
            if path.name.endswith("fleet-tmp"):
                calls += 1
                if calls == 2:
                    raise OSError("injected failure")
            return original_replace(path, target)

        with patch.object(fleet, "git"), patch.object(fleet, "machine", return_value="machine"), patch.object(Path, "replace", fail_second):
            with self.assertRaisesRegex(OSError, "injected failure"):
                fleet.main(["pull-build"])
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        self.assertEqual([], list(self.hermes.rglob("*.fleet-tmp")))

    def test_pull_build_real_fast_forward_and_divergence(self):
        init_repo(self.repo)
        git_in(self.repo, "add", ".")
        git_in(self.repo, "commit", "-q", "-m", "Initial fixture")
        consumer = self.root / "consumer"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(consumer)], check=True)
        (self.repo / "profiles" / "machine" / "p.yaml").write_text("remote: true\n")
        git_in(self.repo, "add", ".")
        git_in(self.repo, "commit", "-q", "-m", "Remote fixture update")
        fleet.REPO = consumer
        fleet.adopt("machine", explicit=True)
        with patch.object(fleet, "machine", return_value="machine"):
            self.assertEqual(0, fleet.main(["pull-build"]))
        self.assertEqual(git_in(self.repo, "rev-parse", "HEAD"), git_in(consumer, "rev-parse", "HEAD"))
        self.assertTrue(fleet.load(self.hermes / "profiles" / "p" / "config.yaml")["remote"])
        before = {path: path.read_bytes() for path in fleet.targets("machine")}
        before[fleet.MANIFEST] = fleet.MANIFEST.read_bytes()
        git_in(consumer, "config", "user.name", "Fleet Test")
        git_in(consumer, "config", "user.email", "fleet@example.invalid")
        (consumer / "local.txt").write_text("consumer edit\n")
        git_in(consumer, "add", "local.txt")
        git_in(consumer, "commit", "-q", "-m", "Divergent consumer")
        (self.repo / "remote.txt").write_text("remote edit\n")
        git_in(self.repo, "add", "remote.txt")
        git_in(self.repo, "commit", "-q", "-m", "Divergent remote")
        with patch.object(fleet, "machine", return_value="machine"):
            with self.assertRaises(subprocess.CalledProcessError):
                fleet.main(["pull-build"])
        self.assertEqual(before, {path: path.read_bytes() for path in before})


class PluginTests(FleetTestCase):
    def test_manage_plugins_false_skips_links_and_checkouts_during_build(self):
        def change(spec):
            spec["machines"]["machine"]["manage_plugins"] = False
            spec["plugins"] = {"x": {"source": "https://example.invalid/x.git", "revision": "a" * 40}}

        self.edit_fleet(change)
        (self.repo / "shared" / "machines" / "machine.yaml").write_text("plugins:\n  enabled: [x]\n")
        self.assertEqual([], fleet.layout_actions("machine"))
        fleet.adopt("machine", explicit=True)
        with patch.object(fleet.subprocess, "run") as run:
            fleet.build(True, "machine")
            run.assert_not_called()
        self.assertFalse((self.hermes / "plugins").exists())
        self.assertFalse((self.hermes / "profiles" / "p" / "plugins").exists())

    def test_build_links_empty_profile_plugins_dir_and_refuses_nonempty(self):
        self.assertEqual(0, fleet.adopt("machine", explicit=True))
        plugins = self.hermes / "profiles" / "p" / "plugins"
        plugins.mkdir()
        out = StringIO()
        with redirect_stdout(out):
            fleet.build(False, "machine")
        self.assertIn("would link", out.getvalue())
        self.assertFalse(plugins.is_symlink())
        fleet.build(True, "machine")
        self.assertEqual("../../plugins", os.readlink(plugins))
        plugins.unlink()
        plugins.mkdir()
        (plugins / "local-plugin").mkdir()
        with self.assertRaisesRegex(RuntimeError, "nonempty profile plugins directory"):
            fleet.build(False, "machine")

    def test_plugin_list_limits_managed_pins_and_rejects_other_values(self):
        self.assertEqual(0, fleet.adopt("machine", explicit=True))
        (self.hermes / "profiles" / "p" / "plugins").symlink_to("../../plugins")

        def change(spec):
            spec["plugins"] = {name: {"source": f"https://example.invalid/{name}.git", "revision": "a" * 40} for name in ["x", "y"]}
            spec["machines"]["machine"]["manage_plugins"] = ["x"]

        spec = self.edit_fleet(change)
        (self.repo / "shared" / "machines" / "machine.yaml").write_text("plugins:\n  enabled: [x, y]\n")
        self.assertEqual([("install", self.hermes / "plugins" / "x", spec["plugins"]["x"])], fleet.layout_actions("machine"))
        self.edit_fleet(lambda spec: spec["machines"]["machine"].update(manage_plugins="x"))
        with self.assertRaisesRegex(RuntimeError, "manage_plugins"):
            fleet.layout_actions("machine")

    def test_pinned_plugin_is_installed_only_where_enabled(self):
        self.assertEqual(0, fleet.adopt("machine", explicit=True))
        (self.hermes / "profiles" / "p" / "plugins").symlink_to("../../plugins")
        pin = {"source": "https://example.invalid/x.git", "revision": "a" * 40}
        self.edit_fleet(lambda spec: spec.update(plugins={"x": pin}))
        self.assertEqual([], fleet.layout_actions("machine"))
        (self.repo / "shared" / "machines" / "machine.yaml").write_text("plugins:\n  enabled: [x]\n")
        self.assertEqual([("install", self.hermes / "plugins" / "x", pin)], fleet.layout_actions("machine"))

    def test_push_target_installs_and_updates_pins_from_pushed_mirror(self):
        source = self.root / "pusher-plugins" / "x"
        source.mkdir(parents=True)
        init_repo(source)
        revisions = []
        for message in ["first", "second"]:
            git_in(source, "commit", "-q", "--allow-empty", "-m", message)
            revisions.append(git_in(source, "rev-parse", "HEAD"))
        self.assertEqual(0, fleet.adopt("machine", explicit=True))
        (self.hermes / "profiles" / "p" / "plugins").symlink_to("../../plugins")
        (self.repo / "shared" / "machines" / "machine.yaml").write_text("plugins:\n  enabled: [x]\n")
        mirror = self.hermes / fleet.PLUGIN_MIRRORS / "x.git"
        for revision in revisions:
            def change(spec):
                spec["plugins"] = {"x": {"source": "https://example.invalid/x.git", "revision": revision}}
                spec["machines"]["machine"]["manage_plugins"] = ["x"]
                spec["machines"]["pusher"] = {"hostnames": ["pusher"], "vars": {}, "profiles": [], "push": {"machine": {"ssh": "h", "path": "p"}}}

            self.edit_fleet(change)
            # What push_targets does over SSH: a bare mirror holding the pinned revision.
            subprocess.run(["git", "init", "-q", "--bare", str(mirror)], check=True)
            git_in(source, "push", "-q", "--force", str(mirror), f"{revision}:refs/heads/fleet-pin")
            fleet.build(True, "machine")
            self.assertEqual(revision, git_in(self.hermes / "plugins" / "x", "rev-parse", "HEAD"))

    def test_switching_enabled_plugin_clones_before_config_and_rolls_back(self):
        source = self.root / "sources" / "new-x"
        source.mkdir(parents=True)
        init_repo(source)
        (source / "plugin.yaml").write_text("name: new-x\n")
        git_in(source, "add", "plugin.yaml")
        git_in(source, "commit", "-q", "-m", "Pinned plugin")
        revision = git_in(source, "rev-parse", "HEAD")
        (source / "later.txt").write_text("unpinned\n")
        git_in(source, "add", "later.txt")
        git_in(source, "commit", "-q", "-m", "Unpinned later work")
        old_plugin = self.hermes / "plugins" / "old-x"
        old_plugin.mkdir(parents=True)
        (old_plugin / "plugin.yaml").write_text("name: old-x\n")
        self.edit_fleet(lambda spec: spec.update(plugins={"new-x": {"source": str(source), "revision": revision}}))
        settings = "  entries:\n    old-x:\n      settings: {mode: kept}\n    new-x:\n      settings: {mode: kept}\n"
        machine = self.repo / "shared" / "machines" / "machine.yaml"
        config = self.hermes / "profiles" / "p" / "config.yaml"
        clone = self.hermes / "plugins" / "new-x"
        # The pin and both settings entries exist, but the old plugin stays enabled.
        machine.write_text("plugins:\n  enabled: [old-x]\n" + settings)
        fleet.adopt("machine", explicit=True)
        fleet.build(True, "machine")
        before_switch = config.read_bytes()
        self.assertFalse(clone.exists())
        # Enabling the new plugin clones the pinned revision before the config names it.
        machine.write_text("plugins:\n  enabled: [new-x]\n" + settings)
        order = []
        apply_layout = fleet.apply_layout

        def recording(action, path, spec):
            order.append((action, path.name, config.read_bytes() == before_switch))
            apply_layout(action, path, spec)

        with patch.object(fleet, "apply_layout", recording):
            fleet.build(True, "machine")
        self.assertEqual([("install", "new-x", True)], order)
        self.assertEqual(revision, git_in(clone, "rev-parse", "HEAD"))
        self.assertEqual(["new-x"], fleet.load(config)["plugins"]["enabled"])
        switched = config.read_bytes()
        written = config.stat().st_mtime_ns
        output = StringIO()
        with patch.object(fleet.subprocess, "run", wraps=fleet.subprocess.run) as run, redirect_stdout(output):
            fleet.build(True, "machine")
        self.assertIn("up to date", output.getvalue())
        self.assertEqual(written, config.stat().st_mtime_ns)
        self.assertFalse([call for call in run.call_args_list if {"clone", "fetch", "checkout"} & set(call.args[0])])
        # Rollback restores the old selection byte for byte and keeps the clone and the old plugin.
        machine.write_text("plugins:\n  enabled: [old-x]\n" + settings)
        fleet.build(True, "machine")
        self.assertEqual(before_switch, config.read_bytes())
        self.assertEqual(revision, git_in(clone, "rev-parse", "HEAD"))
        self.assertTrue((old_plugin / "plugin.yaml").is_file())
        machine.write_text("plugins:\n  enabled: [new-x]\n" + settings)
        fleet.build(True, "machine")
        self.assertEqual(switched, config.read_bytes())


class ClaudePinTests(FleetTestCase):
    def claude_home(self, versions, linked, settings):
        home = self.root / "home"
        store = home / ".local" / "share" / "claude" / "versions"
        store.mkdir(parents=True)
        for version in versions:
            binary = store / version
            binary.write_text("#!/bin/sh\n")
            binary.chmod(0o755)
        (home / ".local" / "bin").mkdir(parents=True)
        if linked:
            (home / ".local" / "bin" / "claude").symlink_to(store / linked)
        (home / ".claude").mkdir()
        (home / ".claude" / "settings.json").write_text(json.dumps(settings))
        fleet.CLAUDE_HOME = home
        return home, store

    def pin(self, version):
        self.edit_fleet(lambda spec: spec.update(claude_code={"version": version}))

    def test_claude_pin_relinks_and_disables_updater_preserving_settings(self):
        home, store = self.claude_home(["2.1.281", "2.1.284"], "2.1.281", {"model": "opus", "env": {"KEEP": "1"}})
        self.pin("2.1.284")
        self.assertEqual(["claude-link", "claude-settings"], [a for a, _, _ in fleet.claude_actions("machine")])
        for action in fleet.claude_actions("machine"):
            fleet.apply_layout(*action)
        self.assertEqual(store / "2.1.284", Path(os.readlink(home / ".local" / "bin" / "claude")))
        settings = json.loads((home / ".claude" / "settings.json").read_text())
        self.assertEqual({"KEEP": "1", "DISABLE_AUTOUPDATER": "1"}, settings["env"])
        self.assertEqual("opus", settings["model"])
        self.assertEqual([], fleet.claude_actions("machine"))

    def test_claude_pin_installs_missing_version_with_existing_build(self):
        home, store = self.claude_home(["2.1.281"], "2.1.281", {})
        self.pin("2.1.284")
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            (store / argv[2]).write_text("#!/bin/sh\n")

        self.assertEqual("claude-install", fleet.claude_actions("machine")[0][0])
        with patch.object(fleet.subprocess, "run", fake_run):
            fleet.apply_layout(*fleet.claude_actions("machine")[0])
        self.assertEqual([[str((store / "2.1.281").resolve()), "install", "2.1.284"]], calls)

    def test_claude_pin_refuses_plain_file_command_and_is_absent_without_pin(self):
        home, _ = self.claude_home(["2.1.284"], None, {})
        (home / ".local" / "bin" / "claude").write_text("#!/bin/sh\n")
        self.assertEqual([], fleet.claude_actions("machine"))
        self.pin("2.1.284")
        with self.assertRaisesRegex(RuntimeError, "non-link claude command"):
            fleet.claude_actions("machine")


class SyncTests(FleetTestCase):
    def set_alert_channel(self):
        self.edit_fleet(lambda spec: spec["machines"]["machine"].update(alert_channel="channel"))
        (self.hermes / ".env").write_text("DISCORD_BOT_TOKEN=test-token\n")

    def test_validate_failure_blocks_commit_and_alerts(self):
        (self.repo / "souls" / "souls.yaml").write_text("machine: [missing]\n")
        with patch.object(fleet, "edits_settling", return_value=False), patch.object(fleet, "machine", return_value="machine"), patch.object(fleet, "git") as git, patch.object(fleet, "notify_sync_failure") as alert:
            with self.assertRaisesRegex(RuntimeError, "unknown SOUL fragment"):
                fleet.sync()
        git.assert_not_called()
        alert.assert_called_once()

    def test_quiet_period_tracks_renames_untracked_files_and_deleted_paths(self):
        recent = self.repo / "new name.md"
        recent.write_text("edit")
        os.utime(recent, (100, 100))
        status = "R  new name.md\0old name.md\0?? absent\0"
        with patch.object(fleet.time, "time", return_value=129), patch.object(fleet.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, status)) as run:
            self.assertTrue(fleet.edits_settling())
        self.assertEqual(["git", "-C", str(self.repo), "status", "--porcelain", "-z", "--untracked-files=all"], run.call_args.args[0])
        with patch.object(fleet.time, "time", return_value=130), patch.object(fleet.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, status)):
            self.assertFalse(fleet.edits_settling())
        with patch.object(fleet.time, "time", return_value=129), patch.object(fleet.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "?? new name.md\0")), patch.object(fleet, "machine", return_value="machine"), patch.object(fleet, "git") as git, patch.object(fleet, "validate") as validate, redirect_stdout(StringIO()) as out:
            self.assertEqual(0, fleet.sync())
        git.assert_not_called()
        validate.assert_not_called()
        self.assertIn("waiting for edits to settle", out.getvalue())

    def test_push_records_only_after_both_commands_succeed(self):
        spec = {"push": {"server": {"ssh": "server-host", "path": "fleet-config"}}}
        state = self.hermes / "cache" / "fleet-push-server.json"
        for failure in ["rsync", "ssh", None]:
            calls = []

            def run(argv, **kwargs):
                calls.append((argv, kwargs))
                if argv[0] == "git":
                    return subprocess.CompletedProcess(argv, 0, "abc123\n")
                self.assertFalse(state.exists())
                self.assertEqual(120, kwargs["timeout"])
                self.assertTrue(kwargs["check"])
                if argv[0] == failure:
                    raise subprocess.CalledProcessError(1, argv)
                return subprocess.CompletedProcess(argv, 0)

            with self.subTest(failure=failure), patch.object(fleet.subprocess, "run", side_effect=run):
                if failure:
                    with self.assertRaises(subprocess.CalledProcessError):
                        fleet.push_targets(spec)
                    self.assertFalse(state.exists())
                else:
                    fleet.push_targets(spec)
                    self.assertEqual({"commit": "abc123"}, json.loads(state.read_text()))
                    self.assertEqual(["rsync", "-a", "--delete", "--exclude", ".git", "--exclude", "__pycache__", "--exclude", "*.fleet-tmp", f"{self.repo}/", "server-host:fleet-config/"], calls[1][0])
                    self.assertEqual(["ssh", "server-host", "HERMES_FLEET_MACHINE=server ~/.local/bin/uv run --quiet --script fleet-config/bin/fleet safe-build"], calls[2][0])
        with patch.object(fleet.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "abc123\n")) as run:
            fleet.push_targets(spec)
        self.assertEqual(1, run.call_count)

    def test_push_sends_listed_pins_before_the_repository(self):
        def change(spec):
            spec["plugins"] = {"x": {"source": "https://example.invalid/x.git", "revision": "b" * 40}}
            spec["machines"]["server"] = {"hostnames": ["server"], "vars": {}, "profiles": [], "manage_plugins": ["x"]}

        self.edit_fleet(change)
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "abc123\n")

        with patch.object(fleet.subprocess, "run", side_effect=run):
            fleet.push_targets({"push": {"server": {"ssh": "server-host", "path": "fleet-config"}}})
        self.assertEqual(["ssh", "server-host", "git init -q --bare .hermes/plugin-mirrors/x.git"], calls[1])
        self.assertEqual(["git", "-C", str(self.hermes / "plugins" / "x"), "push", "-q", "--force", "server-host:.hermes/plugin-mirrors/x.git", "b" * 40 + ":refs/heads/fleet-pin"], calls[2])
        self.assertEqual("rsync", calls[3][0])
        self.assertEqual("ssh", calls[4][0])

    def test_alert_deduplication_and_original_error_survives_post_failure(self):
        self.set_alert_channel()
        with patch.object(fleet.urllib.request, "urlopen") as send, patch.object(fleet.time, "time", return_value=1000):
            fleet.notify_sync_failure("machine", "failure")
            send.assert_not_called()
        with patch.object(fleet.urllib.request, "urlopen") as send, patch.object(fleet.time, "time", return_value=1000 + fleet.ALERT_AFTER):
            fleet.notify_sync_failure("machine", "failure")
            fleet.notify_sync_failure("machine", "failure")
            self.assertEqual(1, send.call_count)
            payload = json.loads(send.call_args.args[0].data)
            self.assertEqual({"parse": []}, payload["allowed_mentions"])
            self.assertEqual("**Fleet sync FAILED on machine**\nfailure", payload["content"])
            fleet.notify_sync_failure("machine", "x" * 1900)
            self.assertEqual(2, send.call_count)
            self.assertEqual(1800, len(json.loads(send.call_args.args[0].data)["content"].split("\n", 1)[1]))
        with patch.object(fleet, "machine", return_value="machine"), patch.object(fleet, "edits_settling", return_value=False), patch.object(fleet, "validate", side_effect=RuntimeError("original failure")), patch.object(fleet.urllib.request, "urlopen", side_effect=OSError("post failed")):
            with self.assertRaisesRegex(RuntimeError, "original failure"):
                fleet.sync()

    def test_failure_without_alert_channel_posts_nothing(self):
        with patch.object(fleet.urllib.request, "urlopen") as send:
            for second in [0, fleet.ALERT_AFTER + 1]:
                with patch.object(fleet.time, "time", return_value=second):
                    fleet.notify_sync_failure("machine", "drift")
        send.assert_not_called()
        self.assertFalse((self.hermes / "cache" / "fleet-sync-alert.json").exists())

    def test_alert_channel_without_token_fails_loudly(self):
        self.edit_fleet(lambda spec: spec["machines"]["machine"].update(alert_channel="channel"))
        with patch.object(fleet.urllib.request, "urlopen") as send, patch.object(fleet.time, "time", return_value=0):
            fleet.notify_sync_failure("machine", "drift")
        with patch.object(fleet.urllib.request, "urlopen") as send, patch.object(fleet.time, "time", return_value=fleet.ALERT_AFTER):
            with self.assertRaisesRegex(RuntimeError, "DISCORD_BOT_TOKEN"):
                fleet.notify_sync_failure("machine", "drift")
        send.assert_not_called()

    def test_successful_sync_builds_pushes_and_clears_alert(self):
        state = self.hermes / "cache" / "fleet-sync-alert.json"
        state.parent.mkdir()
        state.write_text('{"error": "old"}')
        with patch.object(fleet, "machine", return_value="machine"), patch.object(fleet, "edits_settling", return_value=False), patch.object(fleet, "git", return_value=subprocess.CompletedProcess([], 0)), patch.object(fleet, "build", return_value=0) as build, patch.object(fleet, "push_targets") as push, patch.object(fleet, "env_sync", return_value=0):
            self.assertEqual(0, fleet.sync())
        build.assert_called_once_with(True, "machine")
        push.assert_called_once()
        self.assertFalse(state.exists())

    def test_failure_that_clears_within_grace_period_never_alerts(self):
        self.set_alert_channel()
        state = self.hermes / "cache" / "fleet-sync-alert.json"
        with patch.object(fleet.urllib.request, "urlopen") as send:
            for second, error in [(0, "push rejected"), (60, "HTTP2 framing"), (fleet.ALERT_AFTER - 1, "push rejected")]:
                with patch.object(fleet.time, "time", return_value=5000 + second):
                    fleet.notify_sync_failure("machine", error)
            send.assert_not_called()
            self.assertEqual(5000, json.loads(state.read_text())["since"])
            with patch.object(fleet, "machine", return_value="machine"), patch.object(fleet, "edits_settling", return_value=False), patch.object(fleet, "validate"), patch.object(fleet, "git", return_value=subprocess.CompletedProcess([], 0)), patch.object(fleet, "build", return_value=0), patch.object(fleet, "env_sync", return_value=0), patch.object(fleet, "push_targets"):
                self.assertEqual(0, fleet.sync())
            self.assertFalse(state.exists())
            with patch.object(fleet.time, "time", return_value=5000 + fleet.ALERT_AFTER + 1):
                fleet.notify_sync_failure("machine", "push rejected")
            send.assert_not_called()

    def test_persistent_failure_alerts_once_per_distinct_error(self):
        self.set_alert_channel()
        with patch.object(fleet.urllib.request, "urlopen") as send:
            for second, error in [(0, "drift"), (fleet.ALERT_AFTER, "drift"), (fleet.ALERT_AFTER + 60, "drift"), (fleet.ALERT_AFTER + 120, "other"), (fleet.ALERT_AFTER + 180, "drift"), (fleet.ALERT_AFTER + 240, "other")]:
                with patch.object(fleet.time, "time", return_value=second):
                    fleet.notify_sync_failure("machine", error)
            self.assertEqual(2, send.call_count)
            self.assertIn("other", json.loads(send.call_args.args[0].data)["content"])

    def test_unwritable_alert_state_alerts_instead_of_restarting_the_grace_period(self):
        self.set_alert_channel()
        with patch.object(fleet.urllib.request, "urlopen") as send, patch.object(fleet, "write_alert_state", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                fleet.notify_sync_failure("machine", "drift")
        send.assert_called_once()

    def test_state_without_grace_period_counts_as_already_alerted(self):
        self.set_alert_channel()
        state = self.hermes / "cache" / "fleet-sync-alert.json"
        state.parent.mkdir()
        state.write_text('{"error": "drift"}')
        with patch.object(fleet.urllib.request, "urlopen") as send, patch.object(fleet.time, "time", return_value=10 ** 9):
            fleet.notify_sync_failure("machine", "drift")
        send.assert_not_called()

    def test_sync_retries_when_another_machine_pushes_between_fetch_and_push(self):
        origin = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        init_repo(self.repo)
        git_in(self.repo, "add", ".")
        git_in(self.repo, "commit", "-q", "-m", "Initial fixture")
        git_in(self.repo, "remote", "add", "origin", str(origin))
        git_in(self.repo, "push", "-q", "-u", "origin", "main")
        other = self.root / "other"
        subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
        git_in(other, "config", "user.name", "Fleet Test")
        git_in(other, "config", "user.email", "fleet@example.invalid")
        real_git = fleet.git
        raced = []

        def racing_git(*args, check=True):
            # The other machine pushes right after this machine's first fetch.
            if args[0] == "rebase" and not raced:
                raced.append(True)
                (other / "remote.txt").write_text("remote edit\n")
                git_in(other, "add", "remote.txt")
                git_in(other, "commit", "-q", "-m", "Remote edit")
                git_in(other, "push", "-q")
            return real_git(*args, check=check)

        with patch.object(fleet, "machine", return_value="machine"), patch.object(fleet, "edits_settling", return_value=False), patch.object(fleet, "git", side_effect=racing_git), patch.object(fleet.time, "sleep") as sleep, patch.object(fleet, "build", return_value=0), patch.object(fleet, "env_sync", return_value=0), patch.object(fleet, "push_targets"), patch.object(fleet, "notify_sync_failure") as notify, redirect_stdout(StringIO()):
            self.assertEqual(0, fleet.sync())
        sleep.assert_called_once()
        notify.assert_not_called()
        self.assertEqual(git_in(origin, "rev-parse", "main"), git_in(self.repo, "rev-parse", "HEAD"))

    def test_rebase_conflict_restores_a_runnable_checkout(self):
        origin = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        tool = self.repo / "tool.py"
        tool.write_text("VALUE = 0\n")
        init_repo(self.repo)
        git_in(self.repo, "add", ".")
        git_in(self.repo, "commit", "-q", "-m", "Initial fixture")
        git_in(self.repo, "remote", "add", "origin", str(origin))
        git_in(self.repo, "push", "-q", "-u", "origin", "main")
        other = self.root / "other"
        subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
        git_in(other, "config", "user.name", "Fleet Test")
        git_in(other, "config", "user.email", "fleet@example.invalid")
        (other / "tool.py").write_text("VALUE = 2\n")
        git_in(other, "commit", "-q", "-am", "Remote edit")
        git_in(other, "push", "-q")
        tool.write_text("VALUE = 1\n")
        with patch.object(fleet, "machine", return_value="machine"), patch.object(fleet, "edits_settling", return_value=False), patch.object(fleet.time, "sleep"), patch.object(fleet, "build", return_value=0) as build, patch.object(fleet, "notify_sync_failure") as notify, redirect_stdout(StringIO()):
            with self.assertRaises(subprocess.CalledProcessError):
                fleet.sync()
        notify.assert_called_once()
        build.assert_not_called()
        self.assertEqual("VALUE = 1\n", tool.read_text())
        self.assertFalse((self.repo / ".git" / "rebase-merge").exists())
        self.assertFalse((self.repo / ".git" / "rebase-apply").exists())
        # The next run refuses the same conflict again instead of finding a half-finished rebase.
        with patch.object(fleet, "machine", return_value="machine"), patch.object(fleet, "edits_settling", return_value=False), patch.object(fleet.time, "sleep"), patch.object(fleet, "notify_sync_failure") as notify, redirect_stdout(StringIO()):
            with self.assertRaises(subprocess.CalledProcessError):
                fleet.sync()
        notify.assert_called_once()

    def test_sync_leaves_a_rebase_it_did_not_start(self):
        # A worktree layout: .git is a file and the rebase state lives in the real Git directory.
        git_dir = self.root / "separate.git"
        subprocess.run(["git", "init", "-q", "--separate-git-dir", str(git_dir), str(self.repo)], check=True)
        self.assertTrue((self.repo / ".git").is_file())
        for marker in ["rebase-merge", "rebase-apply"]:
            (git_dir / marker).mkdir()
            with self.subTest(marker=marker), patch.object(fleet, "git") as git:
                with self.assertRaisesRegex(RuntimeError, "rebase is already in progress"):
                    fleet.exchange_with_origin()
                git.assert_not_called()
            (git_dir / marker).rmdir()

    def test_sync_rebases_onto_upstream_despite_multi_branch_fetch_head(self):
        origin = self.root / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        init_repo(self.repo)
        git_in(self.repo, "add", ".")
        git_in(self.repo, "commit", "-q", "-m", "Initial fixture")
        git_in(self.repo, "remote", "add", "origin", str(origin))
        git_in(self.repo, "push", "-q", "-u", "origin", "main")
        git_in(self.repo, "push", "-q", "origin", "main:other")
        other = self.root / "other"
        subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
        git_in(other, "config", "user.name", "Fleet Test")
        git_in(other, "config", "user.email", "fleet@example.invalid")
        (other / "remote.txt").write_text("remote edit\n")
        git_in(other, "add", "remote.txt")
        git_in(other, "commit", "-q", "-m", "Remote edit")
        git_in(other, "push", "-q")
        (self.repo / "local.txt").write_text("local edit\n")
        # Another process can rewrite FETCH_HEAD at any moment, so sync must not use it.
        # A directory in its place makes any FETCH_HEAD write fail.
        (self.repo / ".git" / "FETCH_HEAD").mkdir()
        with patch.object(fleet, "machine", return_value="machine"), patch.object(fleet, "edits_settling", return_value=False), patch.object(fleet, "build", return_value=0), patch.object(fleet, "env_sync", return_value=0), patch.object(fleet, "push_targets"), redirect_stdout(StringIO()):
            self.assertEqual(0, fleet.sync())
        self.assertEqual(git_in(origin, "rev-parse", "main"), git_in(self.repo, "rev-parse", "HEAD"))
        self.assertEqual("Remote edit", git_in(self.repo, "log", "-1", "--format=%s", "HEAD~1"))

    def test_sync_restarts_on_new_code_before_build_when_rebase_changes_bin_fleet(self):
        script = self.root / "fleet"
        script.write_text("old code")
        self.addCleanup(setattr, fleet, "SCRIPT", fleet.SCRIPT)
        self.addCleanup(setattr, fleet, "LOADED_SCRIPT", fleet.LOADED_SCRIPT)
        fleet.SCRIPT, fleet.LOADED_SCRIPT = script, b"old code"

        def git(*args, check=True):
            if args[0] == "rebase":
                script.write_text("new code")
            return subprocess.CompletedProcess([], 0)

        class Restarted(Exception):
            pass

        with patch.object(fleet, "machine", return_value="machine"), patch.object(fleet, "edits_settling", return_value=False), patch.object(fleet, "validate"), patch.object(fleet, "git", side_effect=git), patch.object(fleet, "build", return_value=0) as build, patch.object(fleet, "push_targets") as push, patch.object(fleet.os, "execv", side_effect=Restarted) as execv, patch.object(fleet, "notify_sync_failure"), redirect_stdout(StringIO()):
            with self.assertRaises(Restarted):
                fleet.sync()
        self.assertEqual([str(script), "sync"], execv.call_args.args[1][1:])
        build.assert_not_called()
        push.assert_not_called()

    def test_sync_keeps_running_when_bin_fleet_is_unchanged(self):
        script = self.root / "fleet"
        script.write_text("same code")
        self.addCleanup(setattr, fleet, "SCRIPT", fleet.SCRIPT)
        self.addCleanup(setattr, fleet, "LOADED_SCRIPT", fleet.LOADED_SCRIPT)
        fleet.SCRIPT, fleet.LOADED_SCRIPT = script, b"same code"
        with patch.object(fleet, "machine", return_value="machine"), patch.object(fleet, "edits_settling", return_value=False), patch.object(fleet, "validate"), patch.object(fleet, "git", return_value=subprocess.CompletedProcess([], 0)), patch.object(fleet, "build", return_value=0) as build, patch.object(fleet, "push_targets"), patch.object(fleet, "env_sync", return_value=0), patch.object(fleet.os, "execv") as execv:
            self.assertEqual(0, fleet.sync())
        execv.assert_not_called()
        build.assert_called_once_with(True, "machine")


class EnvSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / ".env"
        self.path.write_text("# comment\nA=old\nexport B=\"keep me\"\nVAULT_ROLE_ID=role\nC='x y'\nUNMANAGED=1\n")
        self.path.chmod(0o600)

    def test_rewrites_only_changed_existing_lines(self):
        changed = fleet.rewrite_env(self.path, {"A": "new", "B": "keep me", "VAULT_ROLE_ID": "evil", "NEW": "n", "C": 'q"uote $x'})
        self.assertEqual(["A", "C"], changed)
        text = self.path.read_text()
        self.assertIn("# comment\nA=new\nexport B=\"keep me\"\nVAULT_ROLE_ID=role\n", text)
        self.assertNotIn("NEW=", text)
        self.assertEqual('q"uote $x', fleet.read_dotenv(self.path)["C"])
        self.assertEqual("1", fleet.read_dotenv(self.path)["UNMANAGED"])
        self.assertEqual(0o600, self.path.stat().st_mode & 0o777)
        backup = self.path.with_name(".env.bak-before-openbao-sync")
        self.assertIn("A=old", backup.read_text())

    def test_no_change_writes_nothing(self):
        before = self.path.read_bytes()
        self.assertEqual([], fleet.rewrite_env(self.path, {"A": "old", "B": "keep me", "C": "x y"}))
        self.assertEqual(before, self.path.read_bytes())
        self.assertFalse(self.path.with_name(".env.bak-before-openbao-sync").exists())

    def test_backup_is_kept_from_first_rewrite(self):
        fleet.rewrite_env(self.path, {"A": "one"})
        fleet.rewrite_env(self.path, {"A": "two"})
        self.assertIn("A=old", self.path.with_name(".env.bak-before-openbao-sync").read_text())
        self.assertEqual("two", fleet.read_dotenv(self.path)["A"])

    def test_vault_secrets_merges_paths_in_order_and_revokes(self):
        calls = []

        def fake(addr, method, path, data=None, token=None, timeout=10):
            calls.append((method, path))
            if path == "auth/approle/login":
                return {"auth": {"client_token": "t"}}
            if path == "m/data/shared":
                return {"data": {"data": {"A": "s", "B": "s"}}}
            if path == "m/data/machine":
                return {"data": {"data": {"B": "m"}}}
            return {}

        with patch.object(fleet, "vault_request", fake):
            got = fleet.vault_secrets({"addr": "https://x", "mount_point": "m", "paths": ["shared", "machine"]},
                                      {"VAULT_ROLE_ID": "r", "VAULT_SECRET_ID": "s"})
        self.assertEqual({"A": "s", "B": "m"}, got)
        self.assertEqual(("POST", "auth/token/revoke-self"), calls[-1])


if __name__ == "__main__":
    unittest.main()
