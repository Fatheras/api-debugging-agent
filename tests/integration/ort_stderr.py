"""Test-only stderr filter for the known benign ONNX Runtime PCI warning."""

import re

_EXPECTED_PCI_PATTERN = r"\[0-9a-f\]\+:\[0-9a-f\]\+:\[0-9a-f\]\+\[\.\]\[0-9a-f\]\+"

_BENIGN_ORT_PCI_BUS_ID_WARNING_RE = re.compile(
    r"\A"
    r"(?:\x1b\[[0-9;]*m)?"
    r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)? "
    r"\[W:onnxruntime:[A-Za-z0-9_.-]+, device_discovery\.cc:\d+ GetPciBusId\] "
    r'Skipping pci_bus_id for PCI path at "/sys/[^\s\r\n"\x1b]+" '
    r'because filename (?:"[^\s\r\n"\x1b]+"|[^\s\r\n"\x1b]+) '
    rf'did not match expected pattern of (?:"{_EXPECTED_PCI_PATTERN}"|{_EXPECTED_PCI_PATTERN})'
    r"(?:\x1b\[[0-9;]*m)?"
    r"\Z"
)


def unexpected_docs_index_stderr(stderr: str) -> list[str]:
    """Return stderr lines other than ONNX Runtime's GetPciBusId sysfs warning."""
    return [
        line
        for line in stderr.splitlines()
        if not _BENIGN_ORT_PCI_BUS_ID_WARNING_RE.fullmatch(line)
    ]
