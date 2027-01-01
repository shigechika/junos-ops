"""Tests for junos_ops.snapshot (the standalone ``snapshot`` subcommand)."""

from unittest.mock import MagicMock, patch

from jnpr.junos.exception import RpcError
from lxml import etree

from junos_ops import snapshot


def _dev(personality, model="MX5-T", version="21.4R3-S5.4"):
    """Build a MagicMock device with the given personality/model/version facts."""
    dev = MagicMock()
    dev.facts = {"personality": personality, "model": model, "version": version}
    return dev


def _snapshot_xml(primary_ver: str, alt_ver: str, alt_label: str = "internal (backup)"):
    """Build a minimal get-snapshot-information XML response."""
    root = etree.Element("snapshot-information")
    p_med = etree.SubElement(root, "snapshot-medium")
    p_med.text = "internal (primary)"
    p_sw = etree.SubElement(root, "software-version")
    p_pkg = etree.SubElement(p_sw, "package")
    etree.SubElement(p_pkg, "package-name").text = "junos"
    etree.SubElement(p_pkg, "package-version").text = primary_ver

    a_med = etree.SubElement(root, "snapshot-medium")
    a_med.text = alt_label
    a_sw = etree.SubElement(root, "software-version")
    a_pkg = etree.SubElement(a_sw, "package")
    etree.SubElement(a_pkg, "package-name").text = "junos"
    etree.SubElement(a_pkg, "package-version").text = alt_ver
    return root


class TestCommandSelection:
    """Each supported personality issues the correct request-snapshot RPC."""

    def test_mx_no_args(self, mock_args, capsys):
        dev = _dev("MX")
        dev.rpc.request_snapshot.return_value = etree.Element("output")
        with patch.object(snapshot, "get_alternate_version", return_value="21.4R3-S5.4"):
            result = snapshot.create_snapshot("rt", dev)
        assert result["ok"] is True
        dev.rpc.request_snapshot.assert_called_once_with(dev_timeout=300)
        # core must not print
        assert capsys.readouterr().out == ""

    def test_switch_no_args(self, mock_args):
        dev = _dev("SWITCH", model="EX3400-24T")
        dev.rpc.request_snapshot.return_value = etree.Element("output")
        with patch.object(snapshot, "get_alternate_version", return_value="21.4R3-S5.4"):
            result = snapshot.create_snapshot("sw", dev)
        assert result["ok"] is True
        dev.rpc.request_snapshot.assert_called_once_with(dev_timeout=300)

    def test_srx_branch_slice_alternate(self, mock_args):
        dev = _dev("SRX_BRANCH", model="SRX345")
        dev.rpc.request_snapshot.return_value = etree.Element("output")
        with patch.object(snapshot, "get_alternate_version", return_value="21.4R3-S5.4"):
            result = snapshot.create_snapshot("fw", dev)
        assert result["ok"] is True
        # positional dict (not kwargs) — mirrors delete_snapshots idiom
        dev.rpc.request_snapshot.assert_called_once_with(
            {"slice": "alternate"}, dev_timeout=300
        )

    def test_timeout_override(self, mock_args):
        mock_args.rpc_timeout = 600
        dev = _dev("MX")
        dev.rpc.request_snapshot.return_value = etree.Element("output")
        with patch.object(snapshot, "get_alternate_version", return_value="21.4R3-S5.4"):
            snapshot.create_snapshot("rt", dev)
        dev.rpc.request_snapshot.assert_called_once_with(dev_timeout=600)


class TestUnsupported:
    """Unverified/unknown platforms are skipped without issuing an RPC."""

    def test_srx_highend_skipped(self, mock_args):
        # SRX4600 confirmed to have no `request system snapshot` command.
        dev = _dev("SRX_HIGHEND", model="SRX4600")
        result = snapshot.create_snapshot("fw", dev)
        assert result["ok"] is True
        assert result["skipped"] is True
        assert "unsupported" in result["message"]
        dev.rpc.request_snapshot.assert_not_called()

    def test_srx_midrange_skipped(self, mock_args):
        dev = _dev("SRX_MIDRANGE", model="SRX1500")
        result = snapshot.create_snapshot("fw", dev)
        assert result["ok"] is True
        assert result["skipped"] is True
        dev.rpc.request_snapshot.assert_not_called()

    def test_unknown_personality_skipped(self, mock_args):
        dev = _dev("WHATEVER", model="vMX")
        result = snapshot.create_snapshot("x", dev)
        assert result["ok"] is True
        assert result["skipped"] is True
        dev.rpc.request_snapshot.assert_not_called()


class TestDryRun:
    """--dry-run reports the intended command without issuing the RPC."""

    def test_dry_run(self, mock_args):
        mock_args.dry_run = True
        dev = _dev("MX")
        with patch.object(snapshot, "get_alternate_version", return_value="21.4R3-S5.4"):
            result = snapshot.create_snapshot("rt", dev)
        assert result["ok"] is True
        assert result["dry_run"] is True
        assert "dry-run" in result["message"]
        assert "request system snapshot" in result["message"]
        dev.rpc.request_snapshot.assert_not_called()

    def test_dry_run_still_refuses_downgrade(self, mock_args):
        mock_args.dry_run = True
        mock_args.force = False
        dev = _dev("MX", version="21.4R3-S5.4")
        with patch.object(snapshot, "get_alternate_version", return_value="23.4R2-S1"):
            result = snapshot.create_snapshot("rt", dev)
        assert result["ok"] is False
        assert result["error"] == "would_downgrade_alternate"
        dev.rpc.request_snapshot.assert_not_called()


class TestFailureHandling:
    """RPC outcomes are classified into success / no-space / error results."""

    def test_success(self, mock_args):
        dev = _dev("MX")
        dev.rpc.request_snapshot.return_value = etree.Element("output")
        with patch.object(snapshot, "get_alternate_version", return_value="21.4R3-S5.4"):
            result = snapshot.create_snapshot("rt", dev)
        assert result["ok"] is True
        assert result["error"] is None
        assert "completed" in result["message"]

    def test_out_of_space_non_fatal(self, mock_args):
        dev = _dev("SWITCH", model="EX2300-24T")
        dev.rpc.request_snapshot.side_effect = OSError(
            "error: Not enough space to create snapshot"
        )
        with patch.object(snapshot, "get_alternate_version", return_value="21.4R3-S5.4"):
            result = snapshot.create_snapshot("sw", dev)
        # Out-of-space is a clean, non-fatal, operator-actionable skip.
        assert result["ok"] is True
        assert result["skipped"] is True
        assert result["error"] == "no_space"
        assert "space" in result["message"].lower()

    def test_rpc_error_is_fatal(self, mock_args):
        dev = _dev("MX")
        dev.rpc.request_snapshot.side_effect = RpcError()
        with patch.object(snapshot, "get_alternate_version", return_value="21.4R3-S5.4"):
            result = snapshot.create_snapshot("rt", dev)
        assert result["ok"] is False
        assert result["error"] == "RpcError"
        assert "snapshot failed" in result["message"]


class TestVersionGuard:
    """The guard refuses only snapshots that would downgrade the alternate media."""

    def test_refuse_when_running_older_than_alternate(self, mock_args):
        mock_args.force = False
        dev = _dev("MX", version="21.4R3-S9")
        with patch.object(snapshot, "get_alternate_version", return_value="21.4R3-S10"):
            result = snapshot.create_snapshot("rt", dev)
        assert result["ok"] is False
        assert result["error"] == "would_downgrade_alternate"
        assert "21.4R3-S9" in result["message"]
        assert "21.4R3-S10" in result["message"]
        assert "--force" in result["message"]
        dev.rpc.request_snapshot.assert_not_called()

    def test_proceed_when_same_version(self, mock_args):
        mock_args.force = False
        dev = _dev("MX", version="21.4R3-S10")
        dev.rpc.request_snapshot.return_value = etree.Element("output")
        with patch.object(snapshot, "get_alternate_version", return_value="21.4R3-S10"):
            result = snapshot.create_snapshot("rt", dev)
        assert result["ok"] is True
        assert result["steps"] == []
        dev.rpc.request_snapshot.assert_called_once_with(dev_timeout=300)

    def test_proceed_when_upgrade(self, mock_args):
        mock_args.force = False
        dev = _dev("MX", version="23.4R2-S1")
        dev.rpc.request_snapshot.return_value = etree.Element("output")
        with patch.object(snapshot, "get_alternate_version", return_value="21.4R3-S10"):
            result = snapshot.create_snapshot("rt", dev)
        assert result["ok"] is True
        assert result["steps"] == []
        dev.rpc.request_snapshot.assert_called_once_with(dev_timeout=300)

    def test_force_overrides_downgrade_guard(self, mock_args):
        mock_args.force = True
        dev = _dev("MX", version="21.4R3-S9")
        dev.rpc.request_snapshot.return_value = etree.Element("output")
        with patch.object(snapshot, "get_alternate_version", return_value="21.4R3-S10"):
            result = snapshot.create_snapshot("rt", dev)
        assert result["ok"] is True
        assert any("--force" in step.get("message", "") for step in result["steps"])
        dev.rpc.request_snapshot.assert_called_once_with(dev_timeout=300)

    def test_unreadable_alternate_proceeds_with_warning(self, mock_args):
        mock_args.force = False
        dev = _dev("MX", version="21.4R3-S10")
        dev.rpc.request_snapshot.return_value = etree.Element("output")
        with patch.object(snapshot, "get_alternate_version", return_value=None):
            result = snapshot.create_snapshot("rt", dev)
        assert result["ok"] is True
        assert any(
            "inconclusive" in step.get("message", "") for step in result["steps"]
        )
        dev.rpc.request_snapshot.assert_called_once_with(dev_timeout=300)

    def test_missing_running_version_proceeds_with_warning(self, mock_args):
        mock_args.force = False
        dev = _dev("MX", version=None)
        dev.rpc.request_snapshot.return_value = etree.Element("output")
        with patch.object(snapshot, "get_alternate_version", return_value="21.4R3-S10"):
            result = snapshot.create_snapshot("rt", dev)
        assert result["ok"] is True
        assert any(
            "inconclusive" in step.get("message", "")
            and "running version unavailable" in step.get("message", "")
            for step in result["steps"]
        )
        dev.rpc.request_snapshot.assert_called_once_with(dev_timeout=300)

    def test_compare_version_type_error_proceeds_with_warning(self, mock_args):
        mock_args.force = False
        dev = _dev("MX", version="21.4R3")
        dev.rpc.request_snapshot.return_value = etree.Element("output")
        with (
            patch.object(snapshot, "get_alternate_version", return_value="21.4.1"),
            patch.object(snapshot, "compare_version", side_effect=TypeError("bad cmp")),
        ):
            result = snapshot.create_snapshot("rt", dev)
        assert result["ok"] is True
        assert any(
            "inconclusive" in step.get("message", "") for step in result["steps"]
        )
        dev.rpc.request_snapshot.assert_called_once_with(dev_timeout=300)


class TestGetAlternateVersion:
    """Shared alternate-media version reader across platforms."""

    def test_srx_branch_reads_backup_slot(self):
        dev = _dev("SRX_BRANCH", model="SRX345")
        dev.rpc.get_snapshot_information.return_value = _snapshot_xml(
            "23.4R2-S1", "21.4R3-S10"
        )
        assert snapshot.get_alternate_version(dev) == "21.4R3-S10"
        dev.rpc.get_snapshot_information.assert_called_once_with(media="internal")

    def test_alternate_label_case_insensitive(self):
        dev = _dev("SRX_BRANCH", model="SRX345")
        dev.rpc.get_snapshot_information.return_value = _snapshot_xml(
            "23.4R2-S1", "22.4R3-S2", alt_label="Alternate Slice"
        )
        assert snapshot.get_alternate_version(dev) == "22.4R3-S2"

    def test_switch_falls_back_to_no_media_arg(self):
        dev = _dev("SWITCH", model="EX3400-24T")
        dev.rpc.get_snapshot_information.side_effect = [
            RpcError(),
            _snapshot_xml("22.4R3", "21.4R3-S5"),
        ]
        assert snapshot.get_alternate_version(dev) == "21.4R3-S5"
        assert dev.rpc.get_snapshot_information.call_count == 2

    def test_mx_returns_none_on_rpc_error(self):
        dev = _dev("MX", model="MX5-T")
        dev.rpc.get_snapshot_information.side_effect = RpcError()
        assert snapshot.get_alternate_version(dev) is None
        dev.rpc.get_snapshot_information.assert_called_once_with()

    def test_prefers_jbase_or_junos_package(self):
        root = etree.Element("snapshot-information")
        med = etree.SubElement(root, "snapshot-medium")
        med.text = "internal (backup)"
        sw = etree.SubElement(root, "software-version")
        other = etree.SubElement(sw, "package")
        etree.SubElement(other, "package-name").text = "jkernel"
        etree.SubElement(other, "package-version").text = "99.9R1"
        jbase = etree.SubElement(sw, "package")
        etree.SubElement(jbase, "package-name").text = "jbase-ex-21.4R3-S10"
        etree.SubElement(jbase, "package-version").text = "21.4R3-S10"

        dev = _dev("MX")
        dev.rpc.get_snapshot_information.return_value = root
        assert snapshot.get_alternate_version(dev) == "21.4R3-S10"

    def test_does_not_bleed_into_next_snapshot_medium(self):
        root = etree.Element("snapshot-information")
        backup = etree.SubElement(root, "snapshot-medium")
        backup.text = "internal (backup)"
        primary = etree.SubElement(root, "snapshot-medium")
        primary.text = "internal (primary)"
        sw = etree.SubElement(root, "software-version")
        pkg = etree.SubElement(sw, "package")
        etree.SubElement(pkg, "package-name").text = "junos"
        etree.SubElement(pkg, "package-version").text = "23.4R2"

        dev = _dev("MX")
        dev.rpc.get_snapshot_information.return_value = root
        assert snapshot.get_alternate_version(dev) is None

    def test_returns_none_when_no_alternate_entry(self):
        root = etree.Element("snapshot-information")
        primary = etree.SubElement(root, "snapshot-medium")
        primary.text = "internal (primary)"
        sw = etree.SubElement(root, "software-version")
        pkg = etree.SubElement(sw, "package")
        etree.SubElement(pkg, "package-version").text = "23.4R2"

        dev = _dev("MX")
        dev.rpc.get_snapshot_information.return_value = root
        assert snapshot.get_alternate_version(dev) is None
