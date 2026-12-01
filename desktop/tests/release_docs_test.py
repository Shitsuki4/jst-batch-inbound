"""Isolated release-document tests; never install, start the app, or access ERP.

Requires Python's standard library and Windows PowerShell or pwsh. All generated
fixtures, fake (non-executable) binaries and ZIPs stay in desktop/build.
"""

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile


DESKTOP = Path(__file__).resolve().parents[1]
SHELL = os.environ.get("RELEASE_DOCS_POWERSHELL") or shutil.which("powershell") or shutil.which("pwsh")


@unittest.skipUnless(SHELL, "Windows PowerShell or pwsh is required")
class ReleaseDocsTests(unittest.TestCase):
    def setUp(self):
        build = DESKTOP / "build" / "release-docs-tests"
        build.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="case-", dir=build)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.desktop = self.root / "desktop"
        (self.desktop / "src").mkdir(parents=True)
        shutil.copy2(DESKTOP / "src" / "Receiving.Native.csproj", self.desktop / "src")
        for script in ("release-version.ps1", "package-docs.ps1", "verify-package.ps1",
                       "build-windows.ps1", "build-offline-windows.ps1",
                       "build-deps-windows.ps1", "build-upgrade-windows.ps1"):
            shutil.copy2(DESKTOP / script, self.desktop / script)
        for folder in ("docs", "deps-docs"):
            shutil.copytree(DESKTOP / "installer" / folder, self.desktop / "installer" / folder)
        self.version = ET.parse(self.desktop / "src" / "Receiving.Native.csproj").findtext("PropertyGroup/Version")

    def run_script(self, script, *args, ok=True):
        result = subprocess.run(
            [SHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(self.desktop / script), *map(str, args)],
            cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=30,
        )
        text = result.stdout.decode("utf-8", errors="replace")
        if ok:
            self.assertEqual(result.returncode, 0, text)
        else:
            self.assertNotEqual(result.returncode, 0, text)
        return text

    def payload(self, kind="Portable", name=None):
        output = self.root / (name or kind)
        output.mkdir()
        if kind != "Deps":
            (output / "BUILD-INFO.txt").write_text(
                f"Version={self.version}\nRuntime=win-x64\nCommit=fixture\n", encoding="utf-8")
        self.run_script("package-docs.ps1", "-OutputRoot", output, "-PackageKind", kind)
        return output

    @staticmethod
    def snapshot(path):
        return {p.relative_to(path).as_posix(): p.read_bytes() for p in path.rglob("*") if p.is_file()}

    def test_all_package_kinds_follow_current_and_future_project_versions(self):
        templates = self.snapshot(self.desktop / "installer")
        original = self.version
        for version in (original, "9.8.7"):
            project = self.desktop / "src" / "Receiving.Native.csproj"
            project.write_text(re.sub(r"<Version>[^<]+</Version>", f"<Version>{version}</Version>",
                                      project.read_text(encoding="utf-8")), encoding="utf-8")
            self.version = version
            for kind in ("Portable", "Offline", "Upgrade", "Deps"):
                with self.subTest(version=version, kind=kind):
                    output = self.payload(kind, f"{kind}-{version}")
                    before = self.snapshot(output)
                    self.run_script("package-docs.ps1", "-OutputRoot", output,
                                    "-PackageKind", kind, "-VerifyOnly")
                    self.assertEqual(before, self.snapshot(output), "verification must be read-only")
                    docs = [p for p in output.iterdir() if p.suffix in (".md", ".html", ".txt")
                            and p.name != "BUILD-INFO.txt"]
                    for document in docs:
                        text = document.read_text(encoding="utf-8-sig")
                        self.assertNotRegex(text, r"\{\{[A-Z_]+\}\}")
                        if document.name != "THIRD-PARTY.md":
                            self.assertIn(version, text)
                            self.assertNotIn("4.1.7", text)
                    if kind != "Deps":
                        home = (output / "先读我.html").read_text(encoding="utf-8")
                        manual = (output / "使用说明.md").read_text(encoding="utf-8")
                        self.assertIn(f"ReceivingAssistant-{version}-Offline-Setup.exe", home)
                        self.assertIn(f"ReceivingAssistant-{version}-Upgrade-Setup.exe", manual)
                        self.assertIn(f"ReceivingAssistant-Deps-{version}-Setup.exe", manual)
                        self.assertIn(f"jst-batch-inbound-desktop-{version}-win-x64.zip", manual)
                    else:
                        self.assertIn(f"ReceivingAssistant-Deps-{version}-Setup.exe", docs[0].read_text(encoding="utf-8"))
        self.assertEqual(templates, self.snapshot(self.desktop / "installer"))

    def test_entry_links_and_device_template_remain_unexecuted(self):
        output = self.payload()
        record = "现场设备发版验收记录.md"
        self.assertIn(f'href="{record}"', (output / "先读我.html").read_text(encoding="utf-8"))
        self.assertIn(f"]({record})", (output / "使用说明.md").read_text(encoding="utf-8"))
        text = (output / record).read_text(encoding="utf-8")
        for required in ("型号", "驱动版本", "SHA256", "CAM-01", "SCAN-01", "PDA-01",
                         "第 1 → 2 段", "第 2 → 3 段", "初始实收", "最终实收", "请求号", "重连后请求状态"):
            self.assertIn(required, text)
        summary = text.split("## 汇总结论与签核", 1)[1]
        rows = [line for line in summary.splitlines() if line.startswith("|")][2:]
        self.assertEqual(len(rows), 5)
        self.assertTrue(all("| 未执行 |" in row for row in rows))

    def test_verifier_rejects_stale_unrendered_and_missing_documents_without_writes(self):
        for defect in ("stale-home", "unrendered-manual", "missing-record"):
            with self.subTest(defect=defect):
                output = self.payload(name=defect)
                if defect == "missing-record":
                    (output / "现场设备发版验收记录.md").unlink()
                else:
                    target = output / ("先读我.html" if defect == "stale-home" else "使用说明.md")
                    replacement = "4.1.7" if defect == "stale-home" else "{{APP_VERSION}}"
                    target.write_text(target.read_text(encoding="utf-8").replace(self.version, replacement), encoding="utf-8")
                before = self.snapshot(output)
                self.run_script("package-docs.ps1", "-OutputRoot", output, "-VerifyOnly", ok=False)
                self.assertEqual(before, self.snapshot(output))

    def test_build_info_mismatch_is_not_relabelled(self):
        for info in ("Version=0.0.0\nRuntime=win-x64\n",
                     f"Version={self.version}\nRuntime=other-rid\n",
                     f"Version={self.version}\nVersion={self.version}\nRuntime=win-x64\n"):
            with self.subTest(info=info):
                output = self.root / "bad-build-info"
                output.mkdir(exist_ok=True)
                (output / "BUILD-INFO.txt").write_text(info, encoding="utf-8")
                before = self.snapshot(output)
                self.run_script("package-docs.ps1", "-OutputRoot", output, ok=False)
                self.assertEqual(before, self.snapshot(output))
        (output / "BUILD-INFO.txt").unlink()
        self.run_script("package-docs.ps1", "-OutputRoot", output, "-VerifyOnly", ok=False)

    def test_unknown_tokens_fail_before_creating_output(self):
        source = self.desktop / "installer" / "docs" / "使用说明.md"
        source.write_text(source.read_text(encoding="utf-8") + "\n{{UNKNOWN_TOKEN}}", encoding="utf-8")
        output = self.root / "not-created"
        self.run_script("package-docs.ps1", "-OutputRoot", output, ok=False)
        self.assertFalse(output.exists())

    def test_source_templates_cannot_be_overwritten(self):
        for kind, folder in (("Portable", "docs"), ("Deps", "deps-docs")):
            source = self.desktop / "installer" / folder
            before = self.snapshot(source)
            self.run_script("package-docs.ps1", "-OutputRoot", source, "-PackageKind", kind, ok=False)
            self.assertEqual(before, self.snapshot(source))

    def test_relative_output_follows_powershell_location(self):
        # PowerShell's Set-Location need not change the process working directory.
        # Keep both locations in this fixture and check the documented relative path.
        location = str(self.desktop).replace("'", "''")
        command = (f"Set-Location -LiteralPath '{location}'; "
                   "& ./package-docs.ps1 -OutputRoot relative-preview")
        result = subprocess.run(
            [SHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command],
            cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout.decode("utf-8", errors="replace"))
        self.assertTrue((self.desktop / "relative-preview" / "先读我.html").is_file())
        self.assertFalse((self.root / "relative-preview").exists())

    def test_builders_reject_override_before_accessing_inputs_or_cleaning(self):
        mandatory = ["-WebView2Cab", "not-accessed", "-WebView2CabSha256", "not-accessed",
                     "-InnoCompiler", "not-accessed"]
        cases = (("build-windows.ps1", []), ("build-offline-windows.ps1", mandatory),
                 ("build-deps-windows.ps1", mandatory),
                 ("build-upgrade-windows.ps1", ["-InnoCompiler", "not-accessed"]))
        for script, args in cases:
            with self.subTest(script=script):
                text = self.run_script(script, "-Version", "0.0.0", *args, ok=False)
                self.assertIn("does not match project version", text)
                self.assertFalse((self.desktop / "dist").exists())

    def test_invalid_project_version_is_rejected(self):
        project = self.desktop / "src" / "Receiving.Native.csproj"
        for content in ("<Project><PropertyGroup/></Project>",
                        "<Project><PropertyGroup><Version>4.1</Version></PropertyGroup></Project>",
                        "<Project><PropertyGroup><Version>4.1.0</Version><Version>4.1.1</Version></PropertyGroup></Project>"):
            with self.subTest(content=content):
                project.write_text(content, encoding="utf-8")
                self.run_script("release-version.ps1", ok=False)

    def test_zip_round_trip_and_portable_acceptance_check_documents(self):
        output = self.payload()
        # Non-executable fixtures satisfy structural checks only. Never start them.
        for relative in ("Receiving.Native.exe", "Receiving.Native.dll", "Receiving.Native.deps.json",
                         "Receiving.Native.runtimeconfig.json", "backend/Receiving.Service.exe",
                         "backend/ra-tailnet.exe", "backend/LICENSE-tailscale.txt",
                         *(f"backend/_internal/remote_web/{name}" for name in ("index.html", "remote.js", "remote.css", "icon.svg"))):
            target = output / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"structural fixture only")
        archive = self.root / f"jst-batch-inbound-desktop-{self.version}-win-x64.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as package:
            for file in output.rglob("*"):
                if file.is_file():
                    package.write(file, file.relative_to(output).as_posix())
        extracted = self.root / "extracted"
        with zipfile.ZipFile(archive) as package:
            package.extractall(extracted)
        self.assertEqual(self.snapshot(output), self.snapshot(extracted))
        self.run_script("verify-package.ps1", "-PackageRoot", extracted, "-SkipBackendStart")
        home = extracted / "先读我.html"
        home.write_text(home.read_text(encoding="utf-8").replace(self.version, "0.0.0"), encoding="utf-8")
        self.run_script("verify-package.ps1", "-PackageRoot", extracted, "-SkipBackendStart", ok=False)


if __name__ == "__main__":
    print(f"PowerShell: {SHELL}", flush=True)
    unittest.main(verbosity=2)
