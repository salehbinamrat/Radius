"""Regression tests for source inventory and actual runtime report binding."""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("evidence", ROOT / "scripts/verify-security-evidence.py")
evidence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evidence)


class SecurityEvidenceChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.baseline = json.loads(evidence.BASELINE.read_text())
        self.assertEqual(self.baseline["source"]["status"], "unreleased-lab-only")
        self.raw = b"apk-tools-1.0-r0\n"
        for kind in ("build", "runtime"):
            self.baseline["inventories"][kind] = {
                "count": 1, "sha256": hashlib.sha256(self.raw).hexdigest()}
            (self.root / ("radius-source-" + kind + "-packages.txt")).write_bytes(self.raw)
        (self.root / "radius-live-packages.txt").write_bytes(self.raw)
        ids = {name: "sha256:" + char * 64 for name, char in
               (("api", "a"), ("radius", "b"), ("db", "c"))}
        (self.root / "image-identities.txt").write_text(
            "".join(name + " " + image + "\n" for name, image in ids.items()))
        for name, image in ids.items():
            self.write_report(name, {"Metadata": {"ImageID": image}, "Results": [
                {"Type": "alpine", "Packages": [{"Name": "apk-tools", "Version": "1.0-r0"}]}]})
        source = self.baseline["source"]
        (self.root / "radius-source-runtime.provenance.txt").write_text(
            "\n".join([source["revision"], *source["verified_fix_ancestors"].values(),
                       "radiusd: FreeRADIUS Version " + source["version"] + " (git #" +
                       source["revision"][:9] + "), for host x86_64-pc-linux-musl, built on Nov 24 2026 at 23:00:08",
                       "FreeRADIUS Version " + source["version"]]) + "\n")

    def write_report(self, name, report):
        (self.root / (name + ".vulnerabilities.json")).write_text(json.dumps(report))

    def mutate_report(self, name, change):
        report = json.loads((self.root / (name + ".vulnerabilities.json")).read_text())
        change(report)
        self.write_report(name, report)

    def test_valid_lab_evidence_never_approves_production(self):
        result = evidence.verify(self.root, self.baseline)
        self.assertFalse(result["production_approved"])
        self.assertEqual(result["package_coverage"]["alpine_runtime"], 1)

    def test_reject_different_image(self):
        self.mutate_report("api", lambda r: r["Metadata"].update(ImageID="sha256:" + "f" * 64))
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            evidence.verify(self.root, self.baseline)

    def test_reject_high_vulnerability_even_if_scanner_exit_was_zero(self):
        self.mutate_report("db", lambda r: r["Results"][0].update(
            Vulnerabilities=[{"Severity": "HIGH"}]))
        with self.assertRaisesRegex(ValueError, "vulnerabilities remain"):
            evidence.verify(self.root, self.baseline)

    def test_reject_unreviewed_build_inventory(self):
        (self.root / "radius-source-build-packages.txt").write_bytes(b"apk-tools-2.0-r0\n")
        with self.assertRaisesRegex(ValueError, "inventory changed"):
            evidence.verify(self.root, self.baseline)

    def test_reject_runtime_drift(self):
        (self.root / "radius-live-packages.txt").write_bytes(b"apk-tools-2.0-r0\n")
        with self.assertRaisesRegex(ValueError, "Running daemon package inventory differs"):
            evidence.verify(self.root, self.baseline)

    def test_reject_partial_package_scan(self):
        self.mutate_report("radius", lambda r: r["Results"][0]["Packages"][0].update(Version="9"))
        with self.assertRaisesRegex(ValueError, "coverage differs"):
            evidence.verify(self.root, self.baseline)

    def test_reject_wrong_source_revision(self):
        p = self.root / "radius-source-runtime.provenance.txt"
        p.write_text(p.read_text().replace(self.baseline["source"]["revision"], "bad"))
        with self.assertRaisesRegex(ValueError, "source revision"):
            evidence.verify(self.root, self.baseline)

    def test_native_banner_rejects_wrong_version_revision_or_architecture(self):
        p = self.root / "radius-source-runtime.provenance.txt"
        original = p.read_text()
        source = self.baseline["source"]
        short = source["revision"][:9]
        for wrong in (
            original.replace("(git #" + short + ")", "(git #" + short[:8] + ")"),
            original.replace("(git #" + short + ")", "(git #" + short + "f)"),
            original.replace("(git #" + short + ")", "(git #" + short[:-1] + "0)"),
            original.replace("x86_64-pc-linux-musl", "aarch64-pc-linux-musl"),
            original.replace("x86_64-pc-linux-musl", "x86_64-pc-linux-musl-other"),
            original.replace("FreeRADIUS Version 3.2.11 (", "FreeRADIUS Version 3.2.10 ("),
            original.replace("radiusd: FreeRADIUS Version", "untrusted: FreeRADIUS Version"),
            original + original.splitlines()[3] + "\n",
        ):
            with self.subTest(banner=wrong.splitlines()[3]):
                p.write_text(wrong)
                with self.assertRaisesRegex(ValueError, "version/architecture evidence mismatch"):
                    evidence.verify(self.root, self.baseline)
        p.write_text(original)
        self.assertFalse(evidence.verify(self.root, self.baseline)["production_approved"])

    def test_ci_requires_evidence_verifier(self):
        scan = (ROOT / "scripts/security-scan-ci.sh").read_text()
        self.assertIn("apk info -v | sort", scan)
        self.assertIn('python3 scripts/verify-security-evidence.py "$reports"', scan)
        self.assertIn('exit "$failed"', scan)

    def test_reviewed_expat_transition_accepts_only_exact_delta(self):
        raw = b"expat-2.10.0-r0\nexpat-dev-2.10.0-r0\nlibexpat-2.10.0-r0\nother-1.0-r0\n"
        expected = {"count": 4, "sha256": hashlib.sha256(raw).hexdigest(),
                    "reviewed_transition": self.baseline["inventories"]["build"].get(
                        "reviewed_transition", {
                            "from_version": "2.10.0-r0", "to_version": "2.11.0-r0",
                            "packages": ["expat", "expat-dev", "libexpat"]})}
        updated = raw.replace(b"2.10.0-r0", b"2.11.0-r0")
        self.assertEqual(evidence.inventory(raw, expected, "build"), set(raw.decode().splitlines()))
        self.assertEqual(evidence.inventory(updated, expected, "build"), set(updated.decode().splitlines()))
        for invalid in (updated.replace(b"other-1.0", b"other-2.0"),
                        updated.replace(b"libexpat-2.11.0", b"libexpat-2.12.0"),
                        updated.replace(b"expat-dev-2.11.0", b"expat-dev-2.10.0"),
                        updated.replace(b"other-1.0-r0", b"expat-2.11.0-r0"),
                        updated + b"extra-1.0-r0\n"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                evidence.inventory(invalid, expected, "build")

    def test_reviewed_libffi_transition_keeps_exact_inventory_and_rejects_other_versions(self):
        raw = b"libffi-3.8.1-r0\nother-1.0-r0\n"
        actual = json.loads(evidence.BASELINE.read_text())["inventories"]
        for kind in ("build", "runtime"):
            with self.subTest(kind=kind):
                transitions = [t for t in actual[kind]["additional_reviewed_transitions"]
                               if t["packages"] == ["libffi"]]
                self.assertEqual(len(transitions), 1)
                expected = {"count": 2, "sha256": hashlib.sha256(raw).hexdigest(),
                            "additional_reviewed_transitions": transitions}
                updated = raw.replace(b"3.8.1-r0", b"3.8.2-r0")
                for valid in (raw, updated):
                    self.assertEqual(evidence.inventory(valid, expected, kind),
                                     set(valid.decode().splitlines()))
                for invalid in (updated.replace(b"3.8.2-r0", b"3.8.3-r0"),
                                updated.replace(b"3.8.2-r0", b"3.8.2-r1"),
                                updated.replace(b"other-1.0", b"other-2.0")):
                    with self.assertRaises(ValueError):
                        evidence.inventory(invalid, expected, kind)

    def test_reject_build_runtime_libffi_mismatch_even_with_reviewed_transition(self):
        old = b"apk-tools-1.0-r0\nlibffi-3.8.1-r0\n"
        new = old.replace(b"3.8.1-r0", b"3.8.2-r0")
        transition = {"from_version": "3.8.1-r0", "to_version": "3.8.2-r0",
                      "packages": ["libffi"]}
        for kind, raw in (("build", old), ("runtime", new)):
            self.baseline["inventories"][kind] = {
                "count": 2, "sha256": hashlib.sha256(old).hexdigest(),
                "additional_reviewed_transitions": [transition]}
            (self.root / ("radius-source-" + kind + "-packages.txt")).write_bytes(raw)
        (self.root / "radius-live-packages.txt").write_bytes(new)
        self.mutate_report("radius", lambda r: r["Results"][0]["Packages"].append(
            {"Name": "libffi", "Version": "3.8.2-r0"}))
        with self.assertRaisesRegex(ValueError, "Build/runtime libffi version mismatch"):
            evidence.verify(self.root, self.baseline)
        (self.root / "radius-source-build-packages.txt").write_bytes(new)
        self.assertEqual(evidence.verify(self.root, self.baseline)["package_coverage"]["alpine_runtime"], 2)

    def test_combined_reviewed_transitions_preserve_whole_inventory_hash(self):
        raw = (b"expat-2.10.0-r0\nexpat-dev-2.10.0-r0\n"
               b"libexpat-2.10.0-r0\nlibxml2-2.13.9-r3\nother-1.0-r0\n")
        expected = {"count": 5, "sha256": hashlib.sha256(raw).hexdigest(),
                    "reviewed_transition": {"from_version": "2.10.0-r0",
                        "to_version": "2.11.0-r0", "packages": ["expat", "expat-dev", "libexpat"]},
                    "additional_reviewed_transitions": [{"from_version": "2.13.9-r3",
                        "to_version": "2.13.9-r5", "packages": ["libxml2"]}]}
        expat = raw.replace(b"2.10.0-r0", b"2.11.0-r0")
        xml = raw.replace(b"libxml2-2.13.9-r3", b"libxml2-2.13.9-r5")
        both = expat.replace(b"libxml2-2.13.9-r3", b"libxml2-2.13.9-r5")
        for valid in (raw, expat, xml, both):
            self.assertEqual(evidence.inventory(valid, expected, "build"), set(valid.decode().splitlines()))
        for invalid in (both.replace(b"libxml2-2.13.9-r5", b"libxml2-2.13.9-r2"),
                        both.replace(b"libxml2-2.13.9-r5", b"libxml2-2.13.9-r6"),
                        both.replace(b"expat-dev-2.11.0-r0", b"expat-dev-2.10.0-r0"),
                        both.replace(b"other-1.0-r0", b"other-2.0-r0")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                evidence.inventory(invalid, expected, "build")

    def test_reviewed_security_transitions_require_exact_complete_groups(self):
        actual = json.loads(evidence.BASELINE.read_text())["inventories"]
        for kind in ("build", "runtime"):
            openssl_names = ["libcrypto3", "libssl3"]
            if kind == "build":
                openssl_names += ["openssl", "openssl-dev"]
            for names, old, new in (
                    (openssl_names, "3.5.9-r1" if kind == "build" else "3.5.9-r0", "3.5.10-r0"),
                    (["busybox", "busybox-binsh", "ssl_client"], "1.37.0-r31", "1.37.0-r32")):
                with self.subTest(kind=kind, names=names):
                    transitions = [x for x in actual[kind]["additional_reviewed_transitions"]
                                   if x["packages"] == names]
                    self.assertEqual(len(transitions), 1)
                    self.assertEqual((transitions[0]["from_version"], transitions[0]["to_version"]), (old, new))
                    raw = ("".join(n + "-" + old + "\n" for n in names) + "other-1.0-r0\n").encode()
                    expected = {"count": len(names) + 1, "sha256": hashlib.sha256(raw).hexdigest(),
                                "additional_reviewed_transitions": transitions}
                    updated = raw.replace(old.encode(), new.encode())
                    for valid in (raw, updated):
                        self.assertEqual(evidence.inventory(valid, expected, kind), set(valid.decode().splitlines()))
                    for invalid in (updated.replace((names[0] + "-" + new).encode(), (names[0] + "-" + old).encode()),
                                    updated.replace((names[0] + "-" + new).encode(), (names[0] + "-99.0-r0").encode()),
                                    updated.replace(b"other-1.0", b"other-2.0")):
                        with self.assertRaises(ValueError):
                            evidence.inventory(invalid, expected, kind)
                    if names[0] == "libcrypto3":
                        with self.assertRaises(ValueError):
                            evidence.inventory(raw.replace(old.encode(), b"3.5.9-r2"), expected, kind)

    def test_build_and_runtime_security_floors_are_explicit(self):
        floors = ("busybox>=1.37.0-r32", "busybox-binsh>=1.37.0-r32",
                  "ssl_client>=1.37.0-r32", "libcrypto3>=3.5.10-r0", "libssl3>=3.5.10-r0")
        radius = (ROOT / "radius/Dockerfile").read_text()
        build, runtime = radius.rsplit("\nFROM ", 1)
        database = (ROOT / "tests/postgres-alpine-remediation.Dockerfile").read_text()
        patched, flattened = database.split("\nFROM scratch\n", 1)
        diagnostic = (ROOT / "scripts/freeradius-source-candidate-ci.sh").read_text()
        for stage in (build, runtime, patched, diagnostic):
            for floor in floors:
                self.assertIn("'" + floor + "'", stage)
            self.assertIn('apk info --exists "$pkg"', stage)
            self.assertNotIn("--allow-untrusted", stage)
        for floor in floors:
            self.assertIn("'" + floor + "'", flattened)
        self.assertIn('apk info --exists "$pkg"', flattened)
        self.assertIn("'openssl-dev>=3.5.10-r0'", build)

    def test_reject_openssl_build_runtime_mismatch(self):
        old = b"apk-tools-1.0-r0\nlibcrypto3-3.5.9-r0\nlibssl3-3.5.9-r0\n"
        new = old.replace(b"3.5.9-r0", b"3.5.10-r0")
        transition = {"from_version": "3.5.9-r0", "to_version": "3.5.10-r0",
                      "packages": ["libcrypto3", "libssl3"]}
        for kind, raw in (("build", old), ("runtime", new)):
            self.baseline["inventories"][kind] = {
                "count": 3, "sha256": hashlib.sha256(old).hexdigest(),
                "additional_reviewed_transitions": [transition]}
            (self.root / ("radius-source-" + kind + "-packages.txt")).write_bytes(raw)
        (self.root / "radius-live-packages.txt").write_bytes(new)
        self.mutate_report("radius", lambda report: report["Results"][0]["Packages"].extend([
            {"Name": name, "Version": "3.5.10-r0"} for name in ("libcrypto3", "libssl3")]))
        with self.assertRaisesRegex(ValueError, "Build/runtime libcrypto3 version mismatch"):
            evidence.verify(self.root, self.baseline)
        (self.root / "radius-source-build-packages.txt").write_bytes(new)
        self.assertEqual(evidence.verify(self.root, self.baseline)["package_coverage"]["alpine_runtime"], 3)

    def test_reviewed_xz_transition_rejects_unknown_or_unrelated_changes(self):
        raw = b"other-1.0-r0\nxz-libs-5.8.4-r0\n"
        updated = raw.replace(b"5.8.4-r0", b"5.8.5-r0")
        actual = json.loads(evidence.BASELINE.read_text())["inventories"]
        for kind in ("build", "runtime"):
            with self.subTest(kind=kind):
                transitions = [t for t in actual[kind]["additional_reviewed_transitions"]
                               if t["packages"] == ["xz-libs"]]
                self.assertEqual(len(transitions), 1)
                self.assertEqual((transitions[0]["from_version"], transitions[0]["to_version"]),
                                 ("5.8.4-r0", "5.8.5-r0"))
                expected = {"count": 2, "sha256": hashlib.sha256(raw).hexdigest(),
                            "additional_reviewed_transitions": transitions}
                for valid in (raw, updated):
                    self.assertEqual(evidence.inventory(valid, expected, kind), set(valid.decode().splitlines()))
                for invalid in (updated.replace(b"5.8.5-r0", b"5.8.6-r0"),
                                updated.replace(b"5.8.5-r0", b"5.8.5-r1"),
                                updated.replace(b"other-1.0", b"other-2.0"),
                                updated + b"extra-1.0-r0\n"):
                    with self.assertRaises(ValueError):
                        evidence.inventory(invalid, expected, kind)

    def test_reject_build_runtime_xz_mismatch(self):
        old = b"apk-tools-1.0-r0\nxz-libs-5.8.4-r0\n"
        new = old.replace(b"5.8.4-r0", b"5.8.5-r0")
        transition = {"from_version": "5.8.4-r0", "to_version": "5.8.5-r0",
                      "packages": ["xz-libs"]}
        for kind, raw in (("build", old), ("runtime", new)):
            self.baseline["inventories"][kind] = {
                "count": 2, "sha256": hashlib.sha256(old).hexdigest(),
                "additional_reviewed_transitions": [transition]}
            (self.root / ("radius-source-" + kind + "-packages.txt")).write_bytes(raw)
        (self.root / "radius-live-packages.txt").write_bytes(new)
        self.mutate_report("radius", lambda r: r["Results"][0]["Packages"].append(
            {"Name": "xz-libs", "Version": "5.8.5-r0"}))
        with self.assertRaisesRegex(ValueError, "Build/runtime xz-libs version mismatch"):
            evidence.verify(self.root, self.baseline)
        (self.root / "radius-source-build-packages.txt").write_bytes(new)
        self.assertEqual(evidence.verify(self.root, self.baseline)["package_coverage"]["alpine_runtime"], 2)

    def test_radius_xz_security_floor_in_both_stages(self):
        build, runtime = (ROOT / "radius/Dockerfile").read_text().rsplit("\nFROM ", 1)
        for stage in (build, runtime):
            self.assertEqual(stage.count("'xz-libs>=5.8.5-r0'"), 2)
            self.assertIn('apk info --exists "$pkg"', stage)
