"""Guards that the three places describing this plugin stay in agreement.

The environment variables the code reads, the manifest that drives the guided
setup prompts, and the README table drifted apart once already: the manifest
was missing five variables the code honoured and the README documented. Nothing
failed, because no code path compares them.
"""

import pathlib
import re
import unittest
from typing import ClassVar
from unittest.mock import patch

import hermes_plivo_voice
from hermes_plivo_voice import adapter

REPO = pathlib.Path(__file__).resolve().parent.parent
PKG = REPO / "hermes_plivo_voice"
MANIFEST = PKG / "plugin.yaml"
PYPROJECT = PKG.parent / "pyproject.toml"
README = REPO / "README.md"
OWNER = "plivo-dev"  # GitHub owner every link to this project must sit under


def _env_names_in_code() -> set:
    source = "".join(p.read_text() for p in PKG.glob("*.py"))
    found = set(re.findall(r"PLIVO_VOICE_[A-Z_]+|PLIVO_(?:AUTH_ID|AUTH_TOKEN|PHONE_NUMBER)", source))
    return found


def _registration() -> dict:
    """The keyword arguments register() hands the gateway."""
    recorded: dict = {}

    class _Ctx:
        def register_platform(self, **kwargs):
            recorded.update(kwargs)

        def register_tool(self, **kwargs):
            # Accepted so the stub stays complete if a tool is ever registered
            # again. register() currently registers the platform only.
            pass

    adapter.register(_Ctx())
    return recorded


class EnvironmentParityTests(unittest.TestCase):
    def test_every_variable_the_code_reads_is_in_the_manifest(self):
        declared = set(re.findall(r"name: (PLIVO_[A-Z_]+)", MANIFEST.read_text()))
        self.assertEqual(
            _env_names_in_code() - declared,
            set(),
            "plugin.yaml does not declare every variable the code reads",
        )

    def test_the_manifest_declares_nothing_the_code_ignores(self):
        declared = set(re.findall(r"name: (PLIVO_[A-Z_]+)", MANIFEST.read_text()))
        self.assertEqual(
            declared - _env_names_in_code(),
            set(),
            "plugin.yaml prompts for a variable no code path reads",
        )

    @unittest.skipUnless(README.exists(), "README is not present in this tree")
    def test_every_variable_the_code_reads_is_documented(self):
        documented = set(re.findall(r"PLIVO_[A-Z_]+", README.read_text()))
        self.assertEqual(
            _env_names_in_code() - documented,
            set(),
            "the README does not document every variable the code reads",
        )

    # Read by the hermes-plivo-tools package, not this one. The README names them
    # because the two answer-URL settings are routinely confused, and a reader who
    # does not know which package owns which will set the wrong one.
    SIBLING_PACKAGE_VARS: ClassVar[set] = {"PLIVO_ANSWER_URL", "PLIVO_ANSWER_METHOD"}

    @unittest.skipUnless(README.exists(), "README is not present in this tree")
    def test_the_readme_documents_nothing_that_was_removed(self):
        documented = set(re.findall(r"PLIVO_[A-Z_]+", README.read_text()))
        self.assertEqual(
            documented - _env_names_in_code() - self.SIBLING_PACKAGE_VARS,
            set(),
            "the README documents a variable no code path reads",
        )

    def test_a_sibling_variable_is_named_as_belonging_elsewhere(self):
        """Allowing the name is only safe if the README says whose it is."""
        text = README.read_text()
        for name in self.SIBLING_PACKAGE_VARS:
            if name in text:
                self.assertIn(
                    "make_call", text,
                    f"{name} is documented without saying which package reads it",
                )


class VersionParityTests(unittest.TestCase):
    def test_the_manifest_version_matches_the_package(self):
        manifest_version = re.search(r"^version:\s*(\S+)", MANIFEST.read_text(), re.M)
        self.assertIsNotNone(manifest_version, "plugin.yaml declares no version")
        self.assertEqual(manifest_version.group(1), hermes_plivo_voice.__version__)


class ManifestNamingTests(unittest.TestCase):
    def test_the_manifest_name_yields_the_registered_platform(self):
        """Hermes derives the platform name by stripping a '-platform' suffix.

        See hermes_cli/plugins.py::_platform_name_from_manifest. A manifest name
        that does not follow the convention registers under the wrong platform
        when the package is installed as a directory plugin.
        """
        name = re.search(r"^name:\s*(\S+)", MANIFEST.read_text(), re.M).group(1)
        self.assertTrue(name.endswith("-platform"), f"manifest name is {name!r}")
        self.assertEqual(name[: -len("-platform")], "plivo_voice")


    def test_the_entry_point_name_matches_the_manifest_name(self):
        """The loader reads the entry-point name, not plugin.yaml.

        hermes_cli/plugins.py::_scan_entry_points builds the manifest as
        ``name=ep.name, key=ep.name``, and plugin.yaml is only consulted for
        directory plugins shipped inside Hermes. So editing plugin.yaml alone
        changes nothing for an installed package, which is exactly the mistake
        this catches. Both must say plivo_voice-platform, since the platform name
        is then derived by stripping the suffix.
        """
        declared = re.search(
            r'^"?([A-Za-z0-9_.-]+)"?\s*=\s*"hermes_plivo_voice"',
            PYPROJECT.read_text(), re.M,
        )
        self.assertIsNotNone(declared, "no hermes_agent.plugins entry point found")
        manifest = re.search(r"^name:\s*(\S+)", MANIFEST.read_text(), re.M).group(1)
        self.assertEqual(declared.group(1), manifest)


class PlatformRegistrationTests(unittest.TestCase):
    """What register() tells the gateway. Hermes reads the declared allowlist
    variable itself for its own authorization, and lists the declared credentials
    in the dashboard and the CLI, so neither can be left to convention."""

    def test_the_allowlist_variable_follows_the_platform_convention(self):
        """Every bundled platform declares <PLATFORM>_ALLOWED_USERS."""
        self.assertEqual(
            _registration().get("allowed_users_env"), "PLIVO_VOICE_ALLOWED_USERS"
        )

    def test_the_declared_credentials_are_the_ones_the_plugin_needs(self):
        self.assertEqual(
            _registration().get("required_env"),
            ["PLIVO_AUTH_ID", "PLIVO_AUTH_TOKEN", "PLIVO_PHONE_NUMBER"],
        )

    def test_the_declared_credentials_match_the_manifest(self):
        required = re.search(
            r"^requires_env:\n(.*?)^optional_env:", MANIFEST.read_text(), re.M | re.S
        )
        self.assertIsNotNone(required, "the manifest declares no required variables")
        self.assertEqual(
            re.findall(r"- name: (PLIVO_[A-Z_]+)", required.group(1)),
            adapter.REQUIRED_ENV,
        )

    def test_the_adapter_reads_the_variable_it_declares(self):
        with patch.dict("os.environ", {"PLIVO_VOICE_ALLOWED_USERS": "+14155550100"}, clear=False):
            self.assertEqual(adapter.allowed_callers_setting(), "+14155550100")


if __name__ == "__main__":
    unittest.main()


class QuickStartTests(unittest.TestCase):
    """The commands in the README have to be the ones that work.

    `hermes plugins enable plivo_voice` was documented for a while and fails
    with "Plugin 'plivo_voice' is not installed or bundled", because the loader
    knows a pip-installed plugin by its entry-point name. A quick start whose
    second line errors is worse than no quick start.
    """

    def _entry_point_name(self) -> str:
        block = PYPROJECT.read_text().split('[project.entry-points."hermes_agent.plugins"]')[1]
        return re.search(r'"([^"]+)"\s*=', block).group(1)

    def test_the_readme_enables_the_name_the_loader_knows(self):
        """The README enables the tools package too, so this is a membership
        check rather than an equality one."""
        enables = re.findall(r"hermes plugins enable ([\w.-]+)", README.read_text())
        self.assertIn(
            self._entry_point_name(), enables,
            "the README no longer shows how to enable this plugin",
        )

    def test_the_readme_never_enables_the_bare_platform_name(self):
        """`plivo_voice` is the platform name, not a name the loader accepts."""
        enables = re.findall(r"hermes plugins enable ([\w.-]+)", README.read_text())
        self.assertNotIn(adapter.PLATFORM_NAME, enables)

    def test_the_readme_and_pyproject_name_one_repository(self):
        """A Homepage that 404s is the first thing a new reader meets."""
        pattern = r"github\.com/([\w-]+/[\w.-]+?)(?=[\s/)\"]|$)"
        def _ours(text):
            # Keyed on the owner rather than the repository name, so renaming the
            # repository does not make this test fail for the wrong reason. The
            # upstream Hermes link lives under a different owner and is excluded.
            return {
                m for m in re.findall(pattern, text, flags=re.MULTILINE)
                if m.startswith(f"{OWNER}/")
            }
        in_pyproject = _ours(PYPROJECT.read_text())
        in_readme = _ours(README.read_text())
        self.assertTrue(in_pyproject, "pyproject names no repository for this project")
        # PyPI renders the pyproject URLs in the sidebar, so the README does not
        # have to link back to the repository. It just must not name a different one.
        if in_readme:
            self.assertEqual(
                in_pyproject, in_readme,
                "the README and pyproject point at different repositories",
            )


class PackagedFileTests(unittest.TestCase):
    """MANIFEST.in named hermes_plivo_voice/py.typed, which never existed.

    An include for a missing file is not an error, so the sdist was quietly
    built without it while the manifest claimed typing support.
    """

    def test_every_included_file_exists(self):
        manifest = (REPO / "MANIFEST.in").read_text()
        missing = []
        for line in manifest.splitlines():
            if not line.startswith("include "):
                continue
            for pattern in line[len("include "):].split():
                if "*" in pattern:
                    if not list(REPO.glob(pattern)):
                        missing.append(pattern)
                elif not (REPO / pattern).exists():
                    missing.append(pattern)
        self.assertEqual(missing, [], "MANIFEST.in includes files that do not exist")
