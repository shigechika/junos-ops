"""Create on-demand JUNOS recovery snapshots (``request system snapshot``).

A JUNOS upgrade only rewrites the currently-running boot media; the alternate
(backup) media is **not** refreshed automatically. Over successive upgrades the
alternate drifts and can end up many releases behind ("fossil alternate"). If
the primary media later fails to boot, the device falls back to that stale
alternate and may come up non-routable — turning a recoverable boot glitch into
an outage.

``request system snapshot`` syncs the alternate media to the running system.
This module exposes it as a standalone, on-demand operation so the alternate can
be refreshed deliberately (before a risky change, or on a schedule).

**Primary target: MX.** Both fixed-config MX (MX5/MX10/MX40/MX80, dual eUSB) and
RE/disk-based MX (MX240/MX480/MX960) are where the fossil-alternate problem
actually bites and where a manual snapshot is the real fix.

Per-personality behaviour (``dev.facts["personality"]``). All supported
personalities use the ``request-snapshot`` RPC (the same family the existing
:func:`junos_ops.upgrade.delete_snapshots` uses); verified on hardware that
``request system snapshot`` maps to ``<request-snapshot/>`` on MX5/SRX300:

- ``MX``         -> ``dev.rpc.request_snapshot()``                  (primary use case).
- ``SWITCH``     -> ``dev.rpc.request_snapshot()``                  (EX/QFX recovery
  snapshot). EX2300/EX3400 are chronically tight on free disk and the snapshot
  may not fit; an out-of-space failure is reported as a clean, non-fatal,
  operator-actionable result (not a crash). Note junos-ops already *deletes*
  snapshots on SWITCH to free space before an install, so creating one here is
  a deliberate, separate action.
- ``SRX_BRANCH`` -> ``dev.rpc.request_snapshot({"slice": "alternate"})``
  (low priority: branch SRX keep the alternate slice in sync during normal
  upgrades, so an explicit snapshot is usually unnecessary; supported for
  completeness). The positional-dict arg form avoids the kwarg->bool coercion
  trap documented in ``delete_snapshots``.
- everything else (vmhost MX such as MX204/MX10003, ``SRX_MIDRANGE`` /
  ``SRX_HIGHEND`` — SRX4600 confirmed to have no ``request system snapshot``
  command at all — HA clusters, vMX/vSRX, Junos Evolved, unknown) -> skipped as
  "unsupported / not verified on this platform", non-fatal, with **no RPC
  issued** (we do not guess on hardware we have not verified).

Safety guard: refuse to snapshot when doing so would downgrade the alternate
media (i.e. ``running < alternate``) unless ``--force`` is given, preventing a
stale image from overwriting a newer one. Version comparison reuses
:func:`junos_ops.upgrade.compare_version`. When either version cannot be read
(e.g. fixed-config MX platforms that do not expose alternate-media versions via
``get-snapshot-information``), the snapshot proceeds with an inconclusive
warning step so the guard remains fail-safe.

Core functions return a result ``dict`` and never print.
"""

from logging import getLogger

from lxml import etree

from junos_ops import common
from junos_ops.upgrade import compare_version

logger = getLogger(__name__)

# Supported personalities -> positional RPC args for ``request-snapshot``.
# ``None`` means call with no args (``request system snapshot``). A personality
# absent from this map is treated as unsupported (skipped, no RPC issued).
_SNAPSHOT_RPC_ARGS = {
    "MX": None,
    "SWITCH": None,
    "SRX_BRANCH": {"slice": "alternate"},
}

# Human-readable equivalent CLI command, for dry-run / messages.
_SNAPSHOT_LABEL = {
    "MX": "request system snapshot",
    "SWITCH": "request system snapshot",
    "SRX_BRANCH": "request system snapshot slice alternate",
}

# Snapshot copies the whole root partition to the alternate media and can take
# minutes on slow flash; use a generous default, overridable via --timeout.
DEFAULT_SNAPSHOT_TIMEOUT = 300

# Keywords identifying the backup/alternate slot in <snapshot-medium> text.
_ALT_MEDIA_MARKERS = ("backup", "alternate")

# Preferred package prefixes when extracting a JUNOS version from a
# <software-version> block (falls back to the first <package-version>).
_PREFERRED_PACKAGES = ("jbase", "junos")


def _extract_package_version(sw_elem) -> str | None:
    """Return the JUNOS version string from a ``<software-version>`` element."""
    fallback = None
    for pkg in sw_elem.findall(".//package"):
        ver_elem = pkg.find("package-version")
        if ver_elem is None or not ver_elem.text or not ver_elem.text.strip():
            continue
        ver = ver_elem.text.strip()
        name_elem = pkg.find("package-name")
        pkg_name = (name_elem.text or "").strip().lower() if name_elem is not None else ""
        if pkg_name.startswith(_PREFERRED_PACKAGES):
            return ver
        if fallback is None:
            fallback = ver
    if fallback is not None:
        return fallback
    ver_elem = sw_elem.find(".//package-version")
    if ver_elem is not None and ver_elem.text and ver_elem.text.strip():
        return ver_elem.text.strip()
    return None


def _parse_alternate_version(xml) -> str | None:
    """Extract the alternate/backup media JUNOS version from snapshot XML."""
    if xml is None:
        return None
    for medium in xml.findall(".//snapshot-medium"):
        text = (medium.text or "").strip().lower()
        if not any(marker in text for marker in _ALT_MEDIA_MARKERS):
            continue
        for sib in medium.itersiblings():
            if not isinstance(sib.tag, str):
                continue
            tag = sib.tag.split("}")[-1]
            if tag == "snapshot-medium":
                break
            if tag == "software-version":
                ver = _extract_package_version(sib)
                if ver:
                    return ver
                break
    return None


def get_alternate_version(dev) -> str | None:
    """Read the JUNOS version installed on the alternate/backup boot media.

    Shared helper for :func:`create_snapshot` and future ``snapshot-audit``
    reporting. Uses ``get-snapshot-information`` where supported and returns
    ``None`` when the platform does not report the alternate version (for
    example fixed-config MX platforms that reject media queries) or on error.
    """
    personality = dev.facts.get("personality")
    if personality == "SRX_BRANCH":
        calls = ({"media": "internal"},)
    elif personality == "SWITCH":
        calls = ({"media": "internal"}, {})
    else:
        calls = ({},)

    for kwargs in calls:
        try:
            xml = dev.rpc.get_snapshot_information(**kwargs)
        except Exception as e:  # noqa: BLE001 - any failure means unreadable
            logger.debug(
                "alternate-version probe (%s) failed: %s: %s",
                kwargs,
                type(e).__name__,
                e,
            )
            continue
        ver = _parse_alternate_version(xml)
        if ver:
            return ver
    return None


def _is_out_of_space(message: str) -> bool:
    """Return True if an error message looks like an out-of-space failure."""
    low = message.lower()
    return (
        "not enough space" in low
        or "no space left" in low
        or ("insufficient" in low and "space" in low)
    )


def _classify_failure(result: dict, label: str, exc: Exception) -> dict:
    """Turn an RPC exception into a result dict.

    Out-of-space (common on space-tight EX2300/EX3400) is a clean, non-fatal,
    operator-actionable skip; anything else is a real failure (``ok=False``).
    """
    err_name = type(exc).__name__
    msg = str(exc)
    if _is_out_of_space(msg):
        result["ok"] = True
        result["skipped"] = True
        result["error"] = "no_space"
        result["message"] = (
            "snapshot skipped: not enough free space on the target media "
            "(common on space-tight EX2300/EX3400). " + msg
        ).strip()
        return result
    logger.warning("snapshot: %s: %s", err_name, exc)
    result["ok"] = False
    result["error"] = err_name
    result["message"] = f"snapshot failed: {err_name}: {exc}"
    return result


def create_snapshot(hostname, dev) -> dict:
    """Run ``request system snapshot`` on ``dev`` (sync the alternate media).

    :return: dict with keys ``hostname``, ``ok``, ``dry_run``, ``message``,
        ``error`` and ``steps`` (plus ``skipped`` for no-op / unsupported /
        no-space outcomes). Does not print.
    """
    result = {
        "hostname": hostname,
        "ok": False,
        "dry_run": common.args.dry_run,
        "message": None,
        "error": None,
        "steps": [],
    }

    personality = dev.facts.get("personality")
    if personality not in _SNAPSHOT_RPC_ARGS:
        # Unsupported / unverified platform: do not guess. Non-fatal skip.
        result["ok"] = True
        result["skipped"] = True
        result["message"] = (
            f"snapshot: unsupported / not verified on personality={personality!r} "
            f"(model={dev.facts.get('model')!r}) — skipped"
        )
        return result

    label = _SNAPSHOT_LABEL[personality]
    rpc_args = _SNAPSHOT_RPC_ARGS[personality]

    # Safety guard: refuse to snapshot when running < alternate (would
    # downgrade the alternate media with an older image).
    raw_running = dev.facts.get("version")
    running = raw_running.strip() if isinstance(raw_running, str) else None
    running = running or None
    alternate = get_alternate_version(dev)
    force = getattr(common.args, "force", False)

    cmp_result = None
    if running and alternate:
        try:
            cmp_result = compare_version(running, alternate)
        except (TypeError, ValueError) as e:
            logger.debug(
                "alternate-version compare failed (%r vs %r): %s",
                running,
                alternate,
                e,
            )

    if cmp_result is not None and cmp_result < 0:
        if not force:
            result["ok"] = False
            result["error"] = "would_downgrade_alternate"
            result["message"] = (
                f"snapshot refused: running version {running} is older than "
                f"alternate media version {alternate}; snapshotting would "
                f"downgrade the alternate media. Re-run with --force only if "
                f"you intend to overwrite {alternate} with {running}."
            )
            return result
        result["steps"].append(
            {
                "action": "guard",
                "message": (
                    f"snapshot: --force overrides downgrade guard "
                    f"(running {running} < alternate {alternate})"
                ),
            }
        )
    elif cmp_result is None:
        if not running:
            reason = "running version unavailable"
        elif not alternate:
            reason = "alternate media version unreadable"
        else:
            reason = f"could not compare {running} vs {alternate}"
        result["steps"].append(
            {
                "action": "guard",
                "message": (
                    f"snapshot: alternate-media version check inconclusive "
                    f"({reason}) — proceeding"
                ),
            }
        )

    if common.args.dry_run:
        result["ok"] = True
        result["message"] = f"dry-run: {label}"
        return result

    timeout = getattr(common.args, "rpc_timeout", None) or DEFAULT_SNAPSHOT_TIMEOUT
    try:
        if rpc_args is None:
            rpc = dev.rpc.request_snapshot(dev_timeout=timeout)
        else:
            # Positional dict (not kwargs) to avoid the bool-coercion bug that
            # PyEZ hits with keyword args, as documented in delete_snapshots.
            rpc = dev.rpc.request_snapshot(rpc_args, dev_timeout=timeout)
    except Exception as e:  # noqa: BLE001 - report as a result, never crash
        return _classify_failure(result, label, e)

    xml_str = etree.tostring(rpc, encoding="unicode") if rpc is not None else ""
    logger.debug("snapshot: %s", xml_str)
    result["ok"] = True
    result["message"] = f"snapshot: '{label}' completed"
    return result
