"""Run installed SDK interoperability cases and log individual durations."""

from datetime import datetime, timezone
import importlib
import json
import os
from pathlib import Path
import platform
import sys
import sysconfig
import tempfile
import time
import unittest


LIVE_FEATURES = {
    "test_PYCMP_001_daemon_versions_match_cli",
    "test_PYCOR_001_each_reachable_endpoint_position",
    "test_PYCOR_003_profile_reopens_in_fresh_process",
    "test_PYCOR_009_thirty_plans_are_read_only",
    "test_PYCOR_010_PYCOR_011_revisions_and_rollback",
    "test_PYCOR_012_cell_reads_are_scoped_to_placed_resources",
    "test_PYEDGE_005_stale_revision_conflicts",
    "test_PYEDGE_006_blueprint_body_limit",
    "test_PYEDGE_006_one_mib_client_cap_negative_control",
    "test_PYEDGE_007_unicode_env_reaches_a_live_process",
}

WIRE_FEATURES = (
    "PYCMP_001", "PYCMP_003_hierarchy", "PYCOR_004", "PYCOR_005", "PYCOR_007",
    "PYCOR_008", "PYCOR_009", "PYCOR_012", "PYCOR_014", "PYCOR_015",
    "PYCOR_016_diff", "PYCOR_016_committed", "PYCOR_018", "PYCOR_019",
    "PYEDGE_001", "PYEDGE_002", "PYEDGE_004", "PYEDGE_007", "PYEDGE_008",
    "PYEDGE_010", "PYEDGE_012", "PYFT_002", "PYFT_004", "PYFT_006",
    "PYFT_007", "PYFT_008", "PYFT_010", "PYFT_011",
)

DEFENSIVE_WIRE = (
    "test_PYSEC_001_custom_ca_and_hostname_are_checked",
    "test_PYSEC_005_profile_files_are_private_and_replaced_atomically",
    "test_PYSEC_007_registry_requires_a_secret_before_writing",
)

TEST_MODULES = {
    "t8": ("test_sdk_end_to_end", "SdkEndToEnd"),
    "live": ("review_live", "LiveReview"),
    "restart": ("review_live", "LiveReview"),
    "wire": ("test_review_protocol", "ProtocolReview"),
}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def emit(path, **row):
    with path.open("a", encoding="utf-8") as file:
        print(json.dumps(row, ensure_ascii=False), file=file)


class Result(unittest.TextTestResult):
    def startTest(self, test):
        super().startTest(test)
        self.started = time.monotonic()
        self.started_utc = utc_now()
        self.outcome = "ok"

    def addError(self, test, err):
        super().addError(test, err)
        self.outcome = "error"

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.outcome = "failure"

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.outcome = "skip"

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            self.outcome = "subtest_failure"

    def stopTest(self, test):
        super().stopTest(test)
        emit(REPORT, test=test.id(), outcome=self.outcome, started_utc=self.started_utc,
             elapsed_s=round(time.monotonic() - self.started, 4), python=platform.python_version(),
             platform=platform.system(), suite=SUITE)


def selected(suite, name):
    if suite == "t8":
        return True
    if suite == "live":
        return name in LIVE_FEATURES
    if suite == "restart":
        return "PYFT_001_failover_after_idle" in name
    return any(key in name for key in WIRE_FEATURES) or name in DEFENSIVE_WIRE


def audit_writes(path):
    seen = []

    def hook(event, args):
        if event == "open":
            flags = args[2]
            if not isinstance(flags, int) or not flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT |
                                                           os.O_TRUNC | os.O_APPEND):
                return
        elif event not in {"os.mkdir", "os.rename", "os.replace", "os.remove", "socket.bind"}:
            return
        frame = sys._getframe(1)
        while frame is not None:
            source = Path(frame.f_code.co_filename)
            if source.is_relative_to(path):
                seen.append({"api_method": frame.f_code.co_name, "event": event})
                return
            frame = frame.f_back

    sys.addaudithook(hook)
    return seen


def main():
    global SUITE, REPORT
    SUITE = sys.argv[1]
    suite_src = Path(sys.argv[2]).resolve()
    REPORT = Path(sys.argv[3]).resolve()
    requested = sys.argv[4:]
    sys.path.insert(0, str(suite_src))
    sys.path.insert(0, str(suite_src / "tests"))
    purelib = Path(sysconfig.get_path("purelib")).resolve()
    harness_imports = {mod.split(".")[0] for mod in sys.modules}
    import nabedra_container_apps as nca
    package = Path(nca.__file__).resolve()
    if not package.is_relative_to(purelib):
        raise SystemExit(f"expected installed SDK under {purelib}: got {package}")
    module_name, class_name = TEST_MODULES[SUITE]
    module = importlib.import_module(f"tests.{module_name}")
    fixture = getattr(module, class_name)
    loader = unittest.TestLoader()
    tests = [fixture(name) for name in loader.getTestCaseNames(fixture)
             if selected(SUITE, name) and (not requested or any(key in name for key in requested))]
    if not tests:
        raise SystemExit(f"no cases selected for {SUITE}")
    emit(REPORT, setup=True, platform=platform.platform(), python=sys.version.split()[0],
         SDK=nca.__version__, source="installed", started_utc=utc_now(), cases=len(tests))
    started = time.monotonic()
    audited = audit_writes(package.parent) if os.environ.get("NCA_LAPTOP_AUDIT_WRITES") else None
    audit_paths = (Path.home(), Path(tempfile.gettempdir()), Path.cwd()) if audited is not None else ()

    def paths_snapshot():
        return {str(root): {path.relative_to(root).as_posix() for path in root.rglob("*")}
                for root in audit_paths}

    inventory_before = paths_snapshot() if os.environ.get("NCA_LAPTOP_AUDIT_INVENTORY") else {}
    run = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(unittest.TestSuite(tests))
    unsolicited = []
    if audited is not None:
        unsolicited = [entry for entry in audited if entry["api_method"] not in ("save", "save_profile")]
        emit(REPORT, record="PYCOR-022", SDK_write_or_bind_events=audited,
             unsolicited=unsolicited)
        if inventory_before:
            inventory_after = paths_snapshot()
            emit(REPORT, record="PYCOR-022", inventory_roots=len(inventory_before),
                 inventory_changes={Path(root).name: {"added": sorted(inventory_after[root] - previous),
                                                       "removed": sorted(previous - inventory_after[root])}
                                    for root, previous in inventory_before.items()})
    roots = {mod.split(".")[0] for mod in sys.modules}
    fixtures = {"tests", "review_reference", "review_wire"}
    unexpected = roots - harness_imports - set(sys.stdlib_module_names) - fixtures - {"nabedra_container_apps"}
    emit(REPORT, finished=True, passed=run.wasSuccessful(), elapsed_s=round(time.monotonic() - started, 4),
         executed=run.testsRun, failures=len(run.failures), errors=len(run.errors),
         skipped=len(run.skipped), unexpected_import_roots=sorted(unexpected))
    return 0 if run.wasSuccessful() and not unexpected and not unsolicited else 1


if __name__ == "__main__":
    sys.exit(main())

