"""Guard: tracked files carry no private IPs, e-mails, paths, hostnames or secrets."""

import subprocess

import hygiene_scan as hs
import pytest


def _hits(text, tmp_path, extra=None, build_yaml=None):
    root = tmp_path / "root"
    (root / ".gitea" / "workflows").mkdir(parents=True, exist_ok=True)
    if build_yaml:
        (root / hs.BUILD_YAML).write_text(build_yaml)
    pats = hs.build_patterns(root, extra_file=extra)
    return [(kind, line) for line, kind, _ in hs.scan_text(text, pats)]


def test_flags_ip_email_secret(tmp_path):
    text = "a 192.168.1.5\nb foo@corp.net\nc ghp_" + "x" * 30 + "\n"
    assert _hits(text, tmp_path) == [("ip", 1), ("email", 2), ("secret", 3)]


def test_safe_values_not_flagged(tmp_path):
    text = (
        "user@example.com t@example.test tests@fubala.invalid git@git.example.com\n"
        "10.13.0 /home/fubala /home/user f@1-4@b.ts db.example whoever 192.0.2.5\n"
    )
    assert _hits(text, tmp_path) == []


def test_path_and_hostname(tmp_path):
    text = "/Users/someone/x\n/home/someone/x\nsvc.ns.svc.cluster.local\nbox.lan\n"
    assert [k for k, _ in _hits(text, tmp_path)] == ["path", "path", "hostname", "hostname"]


def test_external_patterns_file(tmp_path):
    extra = tmp_path / "extra.txt"
    extra.write_text("# comment\n\nsomeword\n")
    assert _hits("has someword here\n", tmp_path, extra=str(extra)) == [("external", 1)]
    assert _hits("has someword here\n", tmp_path) == []


def test_internal_domain_derived_from_build_yaml(tmp_path):
    by = '  REG="docker.corp.invalid"\n'
    assert _hits("see X.CORP.invalid\n", tmp_path, build_yaml=by) == [("internal-domain", 1)]
    assert _hits("see x.corp.invalid\n", tmp_path / "other") == []


def test_tracked_files_are_clean():
    try:
        tracked = hs.tracked_files(hs.ROOT)
    except (subprocess.CalledProcessError, OSError):
        pytest.skip("no git checkout")
    if not tracked:
        pytest.skip("no git checkout")
    hits = hs.unallowed(hs.ROOT, hs.scan_tree(hs.ROOT, hs.build_patterns(hs.ROOT)))
    assert not hits, "\n".join(f"{h.path}:{h.line}:{h.kind}" for h in hits)
