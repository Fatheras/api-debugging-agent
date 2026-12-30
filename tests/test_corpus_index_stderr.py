"""Offline regression tests for docs-index stderr classification."""

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.offline

_HELPER_PATH = Path(__file__).resolve().parent / "integration" / "ort_stderr.py"
_SPEC = importlib.util.spec_from_file_location("ort_stderr_under_test", _HELPER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
unexpected_docs_index_stderr = _MODULE.unexpected_docs_index_stderr

_PATTERN = "[0-9a-f]+:[0-9a-f]+:[0-9a-f]+[.][0-9a-f]+"


def _pci_warning(
    *,
    timestamp: str = "2026-12-29 12:34:56.789012345",
    logger: str = "Default",
    line_no: int = 95,
    sysfs_path: str = "/sys/devices/LNXSYSTM:00/synthetic-device-0001",
    filename: str = "synthetic-device-0001",
    quoted_filename: bool = True,
    quoted_pattern: bool = True,
    pattern: str = _PATTERN,
    prefix: str = "",
    suffix: str = "",
    severity: str = "W",
    source_file: str = "device_discovery.cc",
    func: str = "GetPciBusId",
) -> str:
    fname = f'"{filename}"' if quoted_filename else filename
    pat = f'"{pattern}"' if quoted_pattern else pattern
    return (
        f"{prefix}{timestamp} [{severity}:onnxruntime:{logger}, {source_file}:{line_no} {func}] "
        f'Skipping pci_bus_id for PCI path at "{sysfs_path}" '
        f"because filename {fname} did not match expected pattern of {pat}{suffix}"
    )


def test_strict_empty_stderr_would_reject_known_ort_warning() -> None:
    colored = _pci_warning(prefix="\x1b[0;93m", suffix="\x1b[m") + "\n"
    assert bool(colored) is True
    assert unexpected_docs_index_stderr(colored) == []


@pytest.mark.parametrize(
    "stderr",
    [
        "",
        _pci_warning(prefix="\x1b[0;93m", suffix="\x1b[m") + "\n",
        _pci_warning(prefix="\x1b[0;93m", suffix="\x1b[0m") + "\r\n",
        _pci_warning() + "\n",
        _pci_warning(
            timestamp="2026-12-29 12:34:56",
            line_no=133,
            quoted_filename=False,
            quoted_pattern=False,
            sysfs_path="/sys/devices/virtual/synthetic-0002",
            filename="synthetic-0002",
        ) + "\n",
        (
            _pci_warning(
                prefix="\x1b[0;93m",
                suffix="\x1b[m",
                sysfs_path="/sys/devices/LNXSYSTM:00/synthetic-0001",
                filename="synthetic-0001",
            )
            + "\n"
            + _pci_warning(
                line_no=133,
                sysfs_path="/sys/devices/LNXSYSTM:00/synthetic-0002",
                filename="synthetic-0002",
            )
            + "\r\n"
        ),
    ],
    ids=[
        "empty",
        "ansi_colored_lf",
        "ansi_colored_0m_crlf",
        "plain_uncolored",
        "unquoted_no_fractional_seconds",
        "multiple_recognized_mixed_lines",
    ],
)
def test_accepts_empty_and_known_ort_pci_warnings(stderr: str) -> None:
    assert unexpected_docs_index_stderr(stderr) == []


@pytest.mark.parametrize(
    ("stderr", "expected_fragment"),
    [
        (
            _pci_warning(prefix="\x1b[0;93m", suffix="\x1b[m") + "\nERROR: corpus failure\n",
            "ERROR: corpus failure",
        ),
        (
            "WARNING: unexpected preamble\n" + _pci_warning() + "\n",
            "WARNING: unexpected preamble",
        ),
        (
            _pci_warning() + " ERROR: trailing same line\n",
            "ERROR: trailing same line",
        ),
        (
            _pci_warning() + "\rERROR: injected after cr\n",
            "ERROR: injected after cr",
        ),
        (
            "2026-12-29 12:34:56.123 [W:onnxruntime:Default, graph.cc:42 Optimize] Unused node\n",
            "graph.cc:42",
        ),
        (
            "2026-12-29 12:34:56.123 [W:onnxruntime:Default, device_discovery.cc:120 DetectGpuSysfsPaths] Skipping card\n",
            "DetectGpuSysfsPaths",
        ),
        (
            _pci_warning(severity="E") + "\n",
            "[E:onnxruntime:",
        ),
        (
            _pci_warning(source_file="device_discovery.py") + "\n",
            "device_discovery.py",
        ),
        (
            _pci_warning(func="OtherFunc") + "\n",
            "OtherFunc",
        ),
        (
            _pci_warning(sysfs_path="/tmp/not-sysfs/device") + "\n",
            "/tmp/not-sysfs/device",
        ),
        (
            _pci_warning(filename="bad ERROR: oops") + "\n",
            "bad ERROR: oops",
        ),
        (
            _pci_warning(filename='unclosed-quote', quoted_filename=False).replace(
                "filename unclosed-quote", 'filename "unclosed-quote'
            ) + "\n",
            'filename "unclosed-quote',
        ),
        (
            _pci_warning(pattern=".*") + "\n",
            'pattern of ".*"',
        ),
        (
            _pci_warning(prefix="\x1b[0;93m", suffix="\x1b[m").replace(
                "Skipping pci_bus_id", "\x1b[1;31mSkipping pci_bus_id"
            ) + "\n",
            "\x1b[1;31mSkipping pci_bus_id",
        ),
        (
            "WARNING: application config fallback\n",
            "application config fallback",
        ),
        (
            "Traceback (most recent call last):\n  File \"x.py\", line 1, in <module>\nRuntimeError: boom\n",
            "Traceback (most recent call last):",
        ),
        (
            '2026-12-29 12:34:56.123 [W:onnxruntime:Default, device_discovery.cc:95 GetPciBusId] Skipping pci_bus_id for PCI path at "/sys/devices/synthetic"\n',
            "Skipping pci_bus_id",
        ),
        (
            "   \n",
            "   ",
        ),
    ],
    ids=[
        "warning_then_error",
        "error_then_warning",
        "same_line_trailing_error",
        "bare_cr_injected_error",
        "unrelated_ort_graph_warning",
        "unrelated_ort_discovery_warning",
        "ort_error_severity",
        "wrong_source_file",
        "wrong_function",
        "non_sysfs_path",
        "whitespace_error_in_filename",
        "unbalanced_filename_quote",
        "wrong_expected_pattern",
        "embedded_ansi_sequence",
        "unrelated_app_diagnostic",
        "python_traceback",
        "truncated_warning",
        "whitespace_only_line",
    ],
)
def test_rejects_unexpected_and_malformed_stderr(stderr: str, expected_fragment: str) -> None:
    unexpected = unexpected_docs_index_stderr(stderr)
    assert unexpected
    assert any(expected_fragment in line for line in unexpected), unexpected
