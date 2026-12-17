"""Files, snapshots, and background processes, against every way each can fail.

The rest of the failure table in FAILURES.md: a path is
judged on what is actually opened (a link swapped in after the SDK's check
changes nothing), staged parts never outlive a failed or cancelled transfer,
and a background process this session may have started is always ended.
"""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import subprocess
import tarfile
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest
from agents.sandbox import Manifest
from agents.sandbox.errors import (
    ExecTransportError,
    InvalidManifestPathError,
    WorkspaceArchiveReadError,
    WorkspaceArchiveWriteError,
)
from agents.sandbox.manifest import Environment
from agents.sandbox.snapshot import LocalSnapshotSpec
from agents.sandbox.util.tar_utils import UnsafeTarMemberError

import openai_agents_prized._files as files_module
from openai_agents_prized import PrizedSandboxClientOptions, PrizedSandboxSession
from openai_agents_prized._core import STAGE_ROOT
from openai_agents_prized._pty import PTY_ROOT, PtyProcess
from openai_agents_prized._scripts import PTY_START
from tests.conftest import Gate, settle

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from agents.sandbox.session import SandboxSession

    from openai_agents_prized import PrizedSandboxClient
    from tests.fake_prized import FakePrized, FakeSandbox

EXEC = r"/process/execute$"
WRITE_JOIN = "openai-agents-prized-$$"
"""Text only the staged write's join script has."""
READ_COPY = "/proc/$$/fd/3"
"""Text only the staged read's copy script has."""


def _inner(session: SandboxSession) -> PrizedSandboxSession:
    inner = session._inner
    assert isinstance(inner, PrizedSandboxSession)
    return inner


def _local(fake: FakePrized, session: SandboxSession, path: str) -> Path:
    return Path(fake.sandbox(_inner(session).sandbox_id).local(path))


def _staged(fake: FakePrized, session: SandboxSession) -> list[Path]:
    stage = _local(fake, session, STAGE_ROOT)
    return list(stage.iterdir()) if stage.exists() else []


async def _read(session: SandboxSession, path: str) -> bytes:
    handle = await session.read(Path(path))
    with handle:
        data = handle.read()
    assert isinstance(data, bytes)
    return data


def _sleeper() -> str:
    """A command line no other process on this machine has."""
    return f"sleep 900.{uuid.uuid4().int % 10**9}"


def _running(needle: str) -> list[int]:
    """Pids on this machine whose command line is exactly `needle`'s words."""
    want = needle.encode().split()
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")[:-1]
            state = (entry / "stat").read_text().rsplit(") ", 1)[1][:1]
        except (OSError, IndexError):
            continue
        if argv == want and state not in {"Z", "X"}:
            pids.append(int(entry.name))
    return pids


async def _none_running(needle: str) -> bool:
    for _ in range(100):
        if not _running(needle):
            return True
        await asyncio.sleep(0.02)
    return False


def _tar(members: list[tarfile.TarInfo], data: dict[str, bytes] | None = None) -> io.BytesIO:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for info in members:
            payload = (data or {}).get(info.name)
            if payload is not None:
                info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload) if payload is not None else None)
    out.seek(0)
    return out


def _block_input(process_dir: str) -> None:
    """Make the process's input FIFO a directory: nothing can be written there now."""
    fifo = Path(process_dir, "in")
    fifo.unlink()
    fifo.mkdir()


def _link(name: str, target: str) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = tarfile.SYMTYPE
    info.linkname = target
    return info


@pytest.fixture
async def session(make_client: Callable[..., PrizedSandboxClient]) -> AsyncIterator[SandboxSession]:
    created = await make_client().create()
    async with created:
        yield created


# --- write -----------------------------------------------------------------------------


async def test_write_never_follows_a_link_swapped_in_after_the_check(
    session: SandboxSession, fake: FakePrized
) -> None:
    await session.write(Path("target.txt"), io.BytesIO(b"v1\n"))
    outside = _local(fake, session, "/home/prized/outside.txt")
    outside.write_bytes(b"keep\n")
    target = _local(fake, session, "/home/prized/work/target.txt")

    def swap(_: FakeSandbox) -> None:  # after the SDK's check, before the join
        target.unlink()
        target.symlink_to(outside)

    fake.before_exec(WRITE_JOIN, swap)
    with pytest.raises(InvalidManifestPathError):
        await session.write(Path("target.txt"), io.BytesIO(b"through the link\n"))
    assert outside.read_bytes() == b"keep\n"
    assert _staged(fake, session) == []


async def test_write_never_follows_a_directory_swapped_for_a_link(
    session: SandboxSession, fake: FakePrized
) -> None:
    await session.write(Path("sub/first.txt"), io.BytesIO(b"1\n"))
    elsewhere = _local(fake, session, "/home/prized/elsewhere")
    elsewhere.mkdir()
    sub = _local(fake, session, "/home/prized/work/sub")

    def swap(_: FakeSandbox) -> None:
        shutil.rmtree(sub)
        sub.symlink_to(elsewhere)

    fake.before_exec(WRITE_JOIN, swap)
    with pytest.raises(InvalidManifestPathError):
        await session.write(Path("sub/second.txt"), io.BytesIO(b"2\n"))
    assert list(elsewhere.iterdir()) == []


async def test_write_never_lands_in_a_sibling_named_like_the_root_plus_a_newline(
    session: SandboxSession, fake: FakePrized
) -> None:
    # `$(pwd -P)` would cut the newline and judge `/home/prized/work/second.txt`.
    await session.write(Path("sub/first.txt"), io.BytesIO(b"1\n"))
    sibling = _local(fake, session, "/home/prized/work\n")
    sibling.mkdir()
    sub = _local(fake, session, "/home/prized/work/sub")

    def swap(_: FakeSandbox) -> None:
        shutil.rmtree(sub)
        sub.symlink_to(sibling)

    fake.before_exec(WRITE_JOIN, swap)
    with pytest.raises(InvalidManifestPathError):
        await session.write(Path("sub/second.txt"), io.BytesIO(b"2\n"))
    assert list(sibling.iterdir()) == []


async def test_write_replaces_a_hard_link_instead_of_writing_through_it(
    session: SandboxSession, fake: FakePrized
) -> None:
    outside = _local(fake, session, "/home/prized/outside.txt")
    outside.write_bytes(b"keep\n")
    os.link(outside, _local(fake, session, "/home/prized/work/hard.txt"))
    await session.write(Path("hard.txt"), io.BytesIO(b"new\n"))
    assert outside.read_bytes() == b"keep\n"
    assert await _read(session, "hard.txt") == b"new\n"


async def test_write_through_a_link_to_a_name_ending_in_a_newline_is_refused(
    session: SandboxSession, fake: FakePrized
) -> None:
    # The SDK's resolver cuts trailing newlines, so it would judge `t`, not
    # `t\n`: the write is refused rather than approved for another name.
    target = _local(fake, session, "/home/prized/work/t\n")
    target.write_bytes(b"old\n")
    _local(fake, session, "/home/prized/work/link").symlink_to("t\n")
    with pytest.raises(InvalidManifestPathError):
        await session.write(Path("link"), io.BytesIO(b"new\n"))
    assert target.read_bytes() == b"old\n"
    assert not _local(fake, session, "/home/prized/work/t").exists()


async def test_write_cancelled_midway_leaves_no_staged_parts(
    fake: FakePrized,
    gated: Callable[..., PrizedSandboxClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(files_module, "TRANSFER_PART_BYTES", 4096)
    gate = Gate(
        fake,
        lambda r: (
            r.url.path.endswith("/files/upload")
            and r.url.params.get("path", "").endswith("part-0001")
        ),
    )
    client = gated(gate)
    session = await client.create()
    async with session:
        task = asyncio.create_task(session.write(Path("big.bin"), io.BytesIO(b"x" * 10_000)))
        await gate.reached.wait()
        task.cancel()
        gate.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await settle(client)
        assert _staged(fake, session) == []
        assert not _local(fake, session, "/home/prized/work/big.bin").exists()


async def test_write_whose_upload_fails_leaves_no_staged_parts(
    session: SandboxSession, fake: FakePrized, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(files_module, "TRANSFER_PART_BYTES", 4096)
    fake.max_transfer = 4096
    real_upload = fake._upload
    seen: list[str] = []

    def upload_then_fail(sandbox: FakeSandbox, raw: str | None, body: bytes) -> object:
        seen.append(raw or "")
        if len(seen) == 2:
            fake.max_transfer = 1  # the second part is refused: 413
        return real_upload(sandbox, raw, body)

    monkeypatch.setattr(fake, "_upload", upload_then_fail)
    with pytest.raises(WorkspaceArchiveWriteError):
        await session.write(Path("big.bin"), io.BytesIO(b"x" * 10_000))
    assert _staged(fake, session) == []


# --- read ------------------------------------------------------------------------------


async def test_read_never_returns_a_file_a_swapped_link_points_out_to(
    session: SandboxSession, fake: FakePrized
) -> None:
    await session.write(Path("real.txt"), io.BytesIO(b"real\n"))
    secret = _local(fake, session, "/home/prized/secret.txt")
    secret.write_bytes(b"secret\n")
    link = _local(fake, session, "/home/prized/work/link.txt")
    link.symlink_to("real.txt")
    assert await _read(session, "link.txt") == b"real\n"  # a link inside is fine

    def swap(_: FakeSandbox) -> None:
        link.unlink()
        link.symlink_to(secret)

    fake.before_exec(READ_COPY, swap)
    with pytest.raises(InvalidManifestPathError):
        await _read(session, "link.txt")
    assert _staged(fake, session) == []


def _helper_that(tmp_path: Path, helper: str, before: str, after: str = "") -> str:
    """A resolver that lets a process in the sandbox act around the read's own check."""
    wrapper = tmp_path / f"resolver-{uuid.uuid4().hex[:8]}"
    wrapper.write_text(f"""#!/bin/sh
{before}
"{helper}" "$@"
code=$?
{after}
exit $code
""")
    wrapper.chmod(0o755)
    return str(wrapper)


async def _check_reads_with(
    session: SandboxSession,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    before: str,
    after: str,
) -> None:
    inner = _inner(session)
    helper, root, grants = await inner._path_rules()
    wrapper = _helper_that(tmp_path, helper, before, after)

    async def rules() -> tuple[str, str, list[str]]:
        return wrapper, root, grants

    monkeypatch.setattr(inner, "_path_rules", rules)


async def test_read_refuses_a_file_moved_out_while_it_is_checked(
    session: SandboxSession, fake: FakePrized, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    await session.write(Path("x/notes.txt"), io.BytesIO(b"private\n"))
    _local(fake, session, "/home/prized/work/link.txt").symlink_to("x/notes.txt")  # staged
    work_x = _local(fake, session, "/home/prized/work/x")
    private = _local(fake, session, "/home/prized/private")
    # Opened and located inside the workspace; while the resolver checks
    # that place, the file is moved out, and a decoy takes its name.
    await _check_reads_with(
        session,
        monkeypatch,
        tmp_path,
        before=(
            f'mv "{work_x}" "{private}" && mkdir "{work_x}" && echo decoy > "{work_x}/notes.txt"'
        ),
        after="",
    )
    with pytest.raises(WorkspaceArchiveReadError) as caught:
        await _read(session, "link.txt")
    assert caught.value.context.get("reason") == "moved_while_checked"
    assert _staged(fake, session) == []


async def test_read_refuses_a_path_a_link_redirects_while_it_is_checked(
    session: SandboxSession, fake: FakePrized, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    await session.write(Path("x/notes.txt"), io.BytesIO(b"decoy\n"))
    private = _local(fake, session, "/home/prized/private")
    private.mkdir()
    (private / "notes.txt").write_bytes(b"private\n")
    link = _local(fake, session, "/home/prized/work/link.txt")
    link.symlink_to("x/notes.txt")
    work_x = _local(fake, session, "/home/prized/work/x")

    def swap(_: FakeSandbox) -> None:  # after the SDK's own check
        link.unlink()
        link.symlink_to(private / "notes.txt")

    fake.before_exec(READ_COPY, swap)
    # The file opened is outside. For the check only, its directory becomes a
    # link into the workspace, so its path resolves to the decoy.
    moved = private.with_name("private.held")
    await _check_reads_with(
        session,
        monkeypatch,
        tmp_path,
        before=f'mv "{private}" "{moved}" && ln -s "{work_x}" "{private}"',
        after=f'rm "{private}" && mv "{moved}" "{private}"',
    )
    with pytest.raises(WorkspaceArchiveReadError) as caught:
        await _read(session, "link.txt")
    assert caught.value.context.get("reason") == "moved_while_checked"
    assert (private / "notes.txt").read_bytes() == b"private\n"


# --- snapshots ---------------------------------------------------------------------------


async def test_snapshot_stores_links_as_links(session: SandboxSession, fake: FakePrized) -> None:
    secret = _local(fake, session, "/home/prized/secret.txt")
    secret.write_bytes(b"secret\n")
    _local(fake, session, "/home/prized/work/out").symlink_to(secret)
    archive = await session.persist_workspace()
    with archive, tarfile.open(fileobj=archive) as tar:
        member = tar.getmember("./out")
        assert member.issym()
        for info in tar.getmembers():
            if info.isreg():
                extracted = tar.extractfile(info)
                assert extracted is not None
                assert b"secret" not in extracted.read()


async def test_a_virtualenv_comes_back_in_a_new_sandbox(
    make_client: Callable[..., PrizedSandboxClient], fake: FakePrized, tmp_path: Path
) -> None:
    client = make_client()
    snapshot = LocalSnapshotSpec(base_path=tmp_path / "snapshots")
    session = await client.create(snapshot=snapshot)
    async with session:
        made = await session.exec("python3 -m venv --without-pip venv && venv/bin/python -c 1")
        assert made.ok(), made.stderr
        # The interpreter link points outside the workspace, as venv makes it.
        linked = await session.exec("find venv/bin -type l -lname '/*' -printf '%p %l\\n'")
        assert linked.stdout.strip(), "venv made no link to an absolute path"
    # Deleted at the end of the run; the resume makes a new sandbox and
    # restores the snapshot, the interpreter link included.
    state = client.deserialize_session_state(client.serialize_session_state(session.state))
    resumed = await client.resume(state)
    assert _inner(resumed).sandbox_id != _inner(session).sandbox_id
    async with resumed:
        ran = await resumed.exec("venv/bin/python -c 'print(6 * 7)'")
        assert ran.stdout == b"42\n", ran.stderr
        relinked = await resumed.exec("find venv/bin -type l -lname '/*' -printf '%p %l\\n'")
        assert relinked.stdout == linked.stdout


async def test_a_snapshot_with_hard_links_restores(
    make_client: Callable[..., PrizedSandboxClient],
) -> None:
    client = make_client()
    source = await client.create()
    async with source:
        made = await source.exec("printf one > a.txt && ln a.txt b.txt")
        assert made.ok(), made.stderr
        archive = await source.persist_workspace()
        with archive:
            payload = archive.read()
    target = await client.create()
    async with target:
        await target.hydrate_workspace(io.BytesIO(payload))
        assert await _read(target, "a.txt") == b"one"
        assert await _read(target, "b.txt") == b"one"


async def test_cleanup_that_arrives_after_release_leaves_the_sandbox_paused(
    fake: FakePrized, gated: Callable[..., PrizedSandboxClient]
) -> None:
    def staged_read_cleanup(request: httpx.Request) -> bool:
        body = request.content
        return (
            request.url.path.endswith("/process/execute") and b"rm -rf" in body and b"-read" in body
        )

    gate = Gate(fake, staged_read_cleanup, in_flight=True)
    gate.armed = False
    client = gated(gate)
    session = await client.create(options=PrizedSandboxClientOptions(pause_on_exit=True))
    sandbox_id = _inner(session).sandbox_id
    await session.start()
    await session.write(Path("real.txt"), io.BytesIO(b"real\n"))
    _local(fake, session, "/home/prized/work/link.txt").symlink_to("real.txt")
    gate.armed = True
    read = asyncio.create_task(_read(session, "link.txt"))  # staged: the file API refuses links
    await gate.reached.wait()  # read; its cleanup is on its way
    read.cancel()
    with pytest.raises(asyncio.CancelledError):
        await read
    await client.delete(session)  # pause_on_exit: paused
    assert fake.sandbox(sandbox_id).state == "paused"
    gate.release.set()  # the cleanup reaches the edge only now
    await settle(client)
    assert fake.sandbox(sandbox_id).state == "paused"
    cleanup = [r for r in fake.calls("POST", EXEC) if staged_read_cleanup_cmd(r.json)]
    assert cleanup
    assert cleanup[-1].headers.get("prized-auto-resume") == "false"


def staged_read_cleanup_cmd(doc: object) -> bool:
    command = doc.get("command", "") if isinstance(doc, dict) else ""
    return "rm -rf" in command and "-read" in command


async def test_hydrate_refuses_a_member_under_a_link_of_its_own(
    session: SandboxSession, fake: FakePrized
) -> None:
    uploads = len(fake.calls("POST", r"/files/upload$"))
    archive = _tar([_link("d", "/tmp"), tarfile.TarInfo("d/x")], {"d/x": b"x"})
    with pytest.raises(WorkspaceArchiveWriteError):
        await session.hydrate_workspace(archive)
    assert len(fake.calls("POST", r"/files/upload$")) == uploads  # refused before upload


async def test_hydrate_never_writes_through_a_link_already_in_the_workspace(
    session: SandboxSession, fake: FakePrized
) -> None:
    outside = _local(fake, session, "/home/prized/outside")
    outside.mkdir()
    _local(fake, session, "/home/prized/work/d").symlink_to(outside)
    # Only `d/f`, no `d/` entry: the archive alone looks harmless.
    archive = _tar([tarfile.TarInfo("d/f")], {"d/f": b"f"})
    with pytest.raises(WorkspaceArchiveWriteError) as error:
        await session.hydrate_workspace(archive)
    # Refused by the restore's own check, not by whatever tar this machine has.
    assert error.value.context.get("reason") == "link_in_workspace"
    assert list(outside.iterdir()) == []
    assert _staged(fake, session) == []


def _dir(name: str) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    info.mode = 0o700
    return info


def _outside(fake: FakePrized, session: SandboxSession) -> Path:
    outside = _local(fake, session, "/home/prized/outside")
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"keep\n")
    outside.chmod(0o755)
    return outside


def _untouched(outside: Path) -> bool:
    return (
        sorted(p.name for p in outside.iterdir()) == ["keep.txt"]
        and (outside / "keep.txt").read_bytes() == b"keep\n"
        and outside.stat().st_mode & 0o777 == 0o755
    )


@pytest.mark.parametrize(
    ("link", "target", "members"),
    [
        # A link to a directory, absolute or relative through `..`.
        ("d", "{outside}", ["d/f"]),
        ("d", "../outside", ["d/f"]),
        # A link further up: `a` is a real directory, `a/b` the link.
        ("a/b", "{outside}", ["a/b/c/f"]),
        ("a/b", "../../outside", ["a/b/f"]),
        # The archive's own directory entries do not make it safe.
        ("d", "{outside}", ["d/", "d/f"]),
        # A directory member alone: GNU tar replaces the link, BusyBox keeps it.
        ("d", "{outside}", ["d/"]),
        # A link to a file where the archive has a directory.
        ("f", "{outside}/keep.txt", ["f/x"]),
        # A directory name ending in a newline still names the link.
        ("d\n", "{outside}", ["d\n/f"]),
    ],
    ids=[
        "absolute-link-to-a-directory",
        "relative-dotdot-link",
        "link-in-a-parent-directory",
        "relative-dotdot-link-in-a-parent-directory",
        "with-the-archive-directory-entry",
        "directory-member-alone",
        "link-to-a-file",
        "name-ending-in-a-newline",
    ],
)
async def test_hydrate_refuses_a_link_in_the_workspace_where_the_archive_has_a_directory(
    session: SandboxSession, fake: FakePrized, link: str, target: str, members: list[str]
) -> None:
    outside = _outside(fake, session)
    work = _local(fake, session, "/home/prized/work")
    (work / link).parent.mkdir(parents=True, exist_ok=True)
    (work / link).symlink_to(target.format(outside=outside))
    infos = [_dir(m) if m.endswith("/") else tarfile.TarInfo(m) for m in members]
    archive = _tar(infos, {m: b"planted\n" for m in members if not m.endswith("/")})
    with pytest.raises(WorkspaceArchiveWriteError) as error:
        await session.hydrate_workspace(archive)
    assert error.value.context.get("reason") == "link_in_workspace"
    assert _untouched(outside)
    assert (work / link).is_symlink()
    assert _staged(fake, session) == []


async def test_hydrate_replaces_a_link_in_the_workspace_where_the_archive_has_a_file(
    session: SandboxSession, fake: FakePrized
) -> None:
    outside = _outside(fake, session)
    work = _local(fake, session, "/home/prized/work")
    (work / "f").symlink_to(outside / "keep.txt")
    (work / "l").symlink_to(outside)
    archive = _tar([tarfile.TarInfo("f"), _link("l", "f")], {"f": b"restored\n"})
    await session.hydrate_workspace(archive)
    assert _untouched(outside)
    assert not (work / "f").is_symlink()
    assert (work / "f").read_bytes() == b"restored\n"
    assert (work / "l").readlink() == Path("f")


@pytest.mark.parametrize("target", ["{outside}", "../outside", "sub"])
async def test_hydrate_refuses_a_member_under_a_link_the_archive_makes(
    session: SandboxSession, fake: FakePrized, target: str
) -> None:
    outside = _outside(fake, session)
    uploads = len(fake.calls("POST", r"/files/upload$"))
    archive = _tar(
        [_dir("sub/"), _link("d", target.format(outside=outside)), tarfile.TarInfo("d/f")],
        {"d/f": b"planted\n"},
    )
    with pytest.raises(WorkspaceArchiveWriteError) as error:
        await session.hydrate_workspace(archive)
    assert error.value.context.get("reason") == "unsafe_or_invalid_tar"
    assert len(fake.calls("POST", r"/files/upload$")) == uploads  # refused before upload
    assert _untouched(outside)


@pytest.mark.parametrize("target", ["a.txt", "d/keep.txt"])
async def test_hydrate_refuses_a_hard_link_member(
    session: SandboxSession, fake: FakePrized, target: str
) -> None:
    outside = _outside(fake, session)
    _local(fake, session, "/home/prized/work/d").symlink_to(outside)
    uploads = len(fake.calls("POST", r"/files/upload$"))
    hard = tarfile.TarInfo("h")
    hard.type = tarfile.LNKTYPE
    hard.linkname = target
    archive = _tar([tarfile.TarInfo("a.txt"), hard], {"a.txt": b"a\n"})
    with pytest.raises(WorkspaceArchiveWriteError) as error:
        await session.hydrate_workspace(archive)
    assert error.value.context.get("reason") == "unsafe_or_invalid_tar"
    assert len(fake.calls("POST", r"/files/upload$")) == uploads  # refused before upload
    assert _untouched(outside)


def _name_header(kind: str, name: str) -> bytes:
    if kind == "longname":
        return tarfile.TarInfo._create_gnu_long_header(
            name, tarfile.GNUTYPE_LONGNAME, "utf-8", "strict"
        )
    return tarfile.TarInfo._create_pax_generic_header({"path": name}, tarfile.XHDTYPE, "utf-8")


@pytest.mark.parametrize(
    ("first", "second"),
    [("longname", "longname"), ("longname", "pax"), ("pax", "pax")],
    ids=["two-longnames", "longname-then-pax", "two-pax-paths"],
)
async def test_hydrate_extracts_a_member_with_stacked_name_headers_as_checked(
    session: SandboxSession, fake: FakePrized, first: str, second: str
) -> None:
    # Two name headers before one member: Python's tarfile takes the first
    # (`safe`), GNU tar and BusyBox tar the last (`d/f`, through the link).
    outside = _outside(fake, session)
    work = _local(fake, session, "/home/prized/work")
    (work / "d").symlink_to(outside)
    body = b"planted\n"
    member = tarfile.TarInfo("x")
    member.size = len(body)
    raw = _name_header(first, "safe") + _name_header(second, "d/f")
    raw += member.tobuf(tarfile.USTAR_FORMAT) + body.ljust(tarfile.BLOCKSIZE, b"\0")
    raw += b"\0" * tarfile.RECORDSIZE
    with tarfile.open(fileobj=io.BytesIO(raw)) as read:
        assert read.getnames() == ["safe"]  # what the check sees
    await session.hydrate_workspace(io.BytesIO(raw))
    assert (work / "safe").read_bytes() == body
    assert _untouched(outside)
    assert (work / "d").is_symlink()


@pytest.mark.parametrize("mtime", ["inf", "-inf", "nan", "1e400"])
async def test_hydrate_refuses_a_modification_time_that_is_not_a_number(
    session: SandboxSession, fake: FakePrized, mtime: str
) -> None:
    # tarfile reads a pax `mtime` as a float, and cannot write these back.
    uploads = len(fake.calls("POST", r"/files/upload$"))
    raw = tarfile.TarInfo._create_pax_generic_header({"mtime": mtime}, tarfile.XHDTYPE, "utf-8")
    raw += tarfile.TarInfo("x").tobuf(tarfile.USTAR_FORMAT) + b"\0" * tarfile.RECORDSIZE
    with pytest.raises(WorkspaceArchiveWriteError) as error:
        await session.hydrate_workspace(io.BytesIO(raw))
    assert error.value.context.get("reason") == "unsafe_or_invalid_tar"
    assert error.value.context.get("member") == "x"
    assert len(fake.calls("POST", r"/files/upload$")) == uploads  # refused before upload


@pytest.mark.parametrize("record", ["path", "linkpath"])
async def test_hydrate_refuses_a_name_holding_a_nul(
    session: SandboxSession, fake: FakePrized, record: str
) -> None:
    # tarfile keeps a pax record's NUL; tar cuts the name there.
    uploads = len(fake.calls("POST", r"/files/upload$"))
    member = _link("x", "y") if record == "linkpath" else tarfile.TarInfo("x")
    raw = tarfile.TarInfo._create_pax_generic_header({record: "d\0f"}, tarfile.XHDTYPE, "utf-8")
    raw += member.tobuf(tarfile.USTAR_FORMAT) + b"\0" * tarfile.RECORDSIZE
    with pytest.raises(WorkspaceArchiveWriteError) as error:
        await session.hydrate_workspace(io.BytesIO(raw))
    assert error.value.context.get("reason") == "unsafe_or_invalid_tar"
    assert len(fake.calls("POST", r"/files/upload$")) == uploads  # refused before upload


def test_a_restore_member_of_8_gib_or_more_is_refused() -> None:
    # In pax format `tarfile` writes a size from 8**11 up as a `size` record and
    # 0 in the header, which BusyBox tar reads, so the file's bytes would be
    # read as headers. The limit is exactly where that starts.
    assert b" size=" not in _sized("f", 8**11 - 1).tobuf(tarfile.PAX_FORMAT)
    assert b" size=" in _sized("f", 8**11).tobuf(tarfile.PAX_FORMAT)
    assert files_module.MAX_RESTORE_MEMBER_BYTES == 8**11 - 1
    # A header as an archive has it (GNU format holds the size in base-256).
    header = _sized("huge.bin", 8**11).tobuf(tarfile.GNU_FORMAT)
    huge = tarfile.TarInfo.frombuf(header, "utf-8", "surrogateescape")
    assert huge.size == 8**11
    with (
        tarfile.open(fileobj=io.BytesIO(), mode="w") as tar,
        pytest.raises(UnsafeTarMemberError) as error,
    ):
        files_module._checked_member(tar, huge, "huge.bin")
    assert error.value.reason == "file of 8 GiB or more"


def _sized(name: str, size: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.size = size
    return info


async def test_hydrate_refuses_a_file_over_the_limit_before_upload(
    session: SandboxSession, fake: FakePrized, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(files_module, "MAX_RESTORE_MEMBER_BYTES", 7)
    uploads = len(fake.calls("POST", r"/files/upload$"))
    archive = _tar(
        [tarfile.TarInfo("ok"), tarfile.TarInfo("big")], {"ok": b"7 bytes", "big": b"8 bytes!"}
    )
    with pytest.raises(WorkspaceArchiveWriteError) as error:
        await session.hydrate_workspace(archive)
    assert error.value.context.get("reason") == "unsafe_or_invalid_tar"
    assert error.value.context.get("member") == "big"
    assert len(fake.calls("POST", r"/files/upload$")) == uploads  # refused before upload
    assert not _local(fake, session, "/home/prized/work/ok").exists()


def _with_environment(env: dict[str, str]) -> Manifest:
    return Manifest(environment=Environment(value=env))


def _latin1_locale(tmp_path: Path) -> Path:
    localedef = shutil.which("localedef")
    if localedef is None:
        pytest.skip("needs localedef")
    out = tmp_path / "locales"
    out.mkdir()
    made = subprocess.run(
        [localedef, "-i", "en_US", "-f", "ISO-8859-1", str(out / "en_US.ISO-8859-1")],
        capture_output=True,
        check=False,
    )
    if not (out / "en_US.ISO-8859-1").is_dir():
        pytest.skip(f"localedef could not make an ISO-8859-1 locale: {made.stderr[-200:]!r}")
    return out


async def test_hydrate_writes_the_checked_names_in_a_non_utf8_locale(
    make_client: Callable[..., PrizedSandboxClient], fake: FakePrized, tmp_path: Path
) -> None:
    # GNU tar converts a pax name to the locale's charset: `été` would become
    # the Latin-1 bytes of a link the check, holding UTF-8 bytes, never named.
    locales = _latin1_locale(tmp_path)
    env = {"LOCPATH": str(locales), "LC_ALL": "en_US.ISO-8859-1", "LANG": "en_US.ISO-8859-1"}
    session = await make_client().create(manifest=_with_environment(env))
    async with session:
        outside = _outside(fake, session)
        work = _local(fake, session, "/home/prized/work")
        (work / os.fsdecode("été".encode("latin-1"))).symlink_to(outside)
        archive = _tar([tarfile.TarInfo("été/f")], {"été/f": b"restored\n"})
        await session.hydrate_workspace(archive)
        assert _untouched(outside)
        assert (work / "été" / "f").read_bytes() == b"restored\n"


async def test_hydrate_ignores_tar_options_in_the_environment(
    make_client: Callable[..., PrizedSandboxClient], fake: FakePrized
) -> None:
    env = {"TAR_OPTIONS": "--transform=s,^safe$,d/f,"}
    session = await make_client().create(manifest=_with_environment(env))
    async with session:
        outside = _outside(fake, session)
        work = _local(fake, session, "/home/prized/work")
        (work / "d").symlink_to(outside)
        await session.hydrate_workspace(_tar([tarfile.TarInfo("safe")], {"safe": b"safe\n"}))
        assert _untouched(outside)
        assert (work / "safe").read_bytes() == b"safe\n"


async def test_snapshot_ignores_tar_options_in_the_environment(
    make_client: Callable[..., PrizedSandboxClient], fake: FakePrized
) -> None:
    session = await make_client().create(
        manifest=_with_environment({"TAR_OPTIONS": "--dereference"})
    )
    async with session:
        secret = _local(fake, session, "/home/prized/secret.txt")
        secret.write_bytes(b"secret\n")
        _local(fake, session, "/home/prized/work/out").symlink_to(secret)
        archive = await session.persist_workspace()
        with archive, tarfile.open(fileobj=archive) as tar:
            assert tar.getmember("./out").issym()


@pytest.mark.parametrize("part_bytes", [None, 3], ids=["one-part", "three-byte-parts"])
@pytest.mark.parametrize("link", ["-d", "-L", "d\nx"], ids=["dash-d", "dash-L", "newline"])
async def test_hydrate_checks_every_name_whatever_its_shape_or_upload_parts(
    session: SandboxSession,
    fake: FakePrized,
    monkeypatch: pytest.MonkeyPatch,
    link: str,
    part_bytes: int | None,
) -> None:
    # Names `[ -L ]` could take for an option, and a list whose entries
    # straddle `dirs-NNNN` parts.
    if part_bytes:
        monkeypatch.setattr(files_module, "TRANSFER_PART_BYTES", part_bytes)
    outside = _outside(fake, session)
    work = _local(fake, session, "/home/prized/work")
    (work / link).symlink_to(outside)
    names = ["aa/x", f"{link}/f", "zz/y"]
    archive = _tar([tarfile.TarInfo(n) for n in names], dict.fromkeys(names, b"planted\n"))
    with pytest.raises(WorkspaceArchiveWriteError) as error:
        await session.hydrate_workspace(archive)
    assert error.value.context.get("reason") == "link_in_workspace"
    assert _untouched(outside)
    assert _staged(fake, session) == []


async def test_hydrate_restores_a_file_named_with_a_trailing_slash_as_a_file(
    session: SandboxSession, fake: FakePrized
) -> None:
    # tar takes a regular file named `d/` for a directory; the check does not.
    outside = _outside(fake, session)
    work = _local(fake, session, "/home/prized/work")
    (work / "d").symlink_to(outside)
    info = tarfile.TarInfo("d/")
    info.size = 8
    raw = info.tobuf(tarfile.USTAR_FORMAT) + b"planted\n".ljust(tarfile.BLOCKSIZE, b"\0")
    raw += b"\0" * tarfile.RECORDSIZE
    await session.hydrate_workspace(io.BytesIO(raw))
    assert _untouched(outside)
    assert not (work / "d").is_symlink()
    assert (work / "d").read_bytes() == b"planted\n"


async def test_a_snapshot_restores_over_the_workspace_it_was_taken_from(
    session: SandboxSession,
) -> None:
    # The workspace's own links (a virtualenv's) are where the archive has
    # links too, never where it has a directory: the restore goes through.
    made = await session.exec("python3 -m venv --without-pip venv && printf a > a.txt")
    assert made.ok(), made.stderr
    archive = await session.persist_workspace()
    with archive:
        payload = archive.read()
    await session.hydrate_workspace(io.BytesIO(payload))
    ran = await session.exec("venv/bin/python -c 'print(6 * 7)' && cat a.txt")
    assert ran.stdout == b"42\na", ran.stderr


async def test_snapshots_refuse_a_workspace_root_swapped_for_a_link(
    session: SandboxSession, fake: FakePrized
) -> None:
    await session.write(Path("a.txt"), io.BytesIO(b"a\n"))
    private = _local(fake, session, "/home/prized/private")
    private.mkdir()
    (private / "secret.txt").write_bytes(b"secret\n")
    work = _local(fake, session, "/home/prized/work")
    work.rename(work.with_name("work.moved"))
    work.symlink_to(private)
    with pytest.raises(WorkspaceArchiveReadError) as read_error:
        await session.persist_workspace()
    assert read_error.value.context.get("reason") == "workspace_root_is_a_link"
    archive = _tar([tarfile.TarInfo("planted.txt")], {"planted.txt": b"planted\n"})
    with pytest.raises(WorkspaceArchiveWriteError) as write_error:
        await session.hydrate_workspace(archive)
    assert write_error.value.context.get("reason") == "workspace_root_is_a_link"
    assert sorted(p.name for p in private.iterdir()) == ["secret.txt"]
    assert _staged(fake, session) == []


async def test_snapshots_refuse_a_root_linked_to_a_sibling_named_like_it_plus_a_newline(
    session: SandboxSession, fake: FakePrized
) -> None:
    # `$(pwd -P)` would cut the newline, so the sibling would pass for the root.
    await session.write(Path("a.txt"), io.BytesIO(b"a\n"))
    sibling = _local(fake, session, "/home/prized/work\n")
    sibling.mkdir()
    (sibling / "secret.txt").write_bytes(b"secret\n")
    work = _local(fake, session, "/home/prized/work")
    work.rename(work.with_name("work.moved"))
    work.symlink_to(sibling)
    with pytest.raises(WorkspaceArchiveReadError) as read_error:
        await session.persist_workspace()
    assert read_error.value.context.get("reason") == "workspace_root_is_a_link"
    archive = _tar([tarfile.TarInfo("planted.txt")], {"planted.txt": b"planted\n"})
    with pytest.raises(WorkspaceArchiveWriteError) as write_error:
        await session.hydrate_workspace(archive)
    assert write_error.value.context.get("reason") == "workspace_root_is_a_link"
    assert sorted(p.name for p in sibling.iterdir()) == ["secret.txt"]
    assert _staged(fake, session) == []


# --- background processes ----------------------------------------------------------------


async def test_start_whose_answer_is_lost_kills_the_process(
    session: SandboxSession, fake: FakePrized
) -> None:
    fake.lose("POST", EXEC, command="mkfifo")
    sleeper = _sleeper()
    with pytest.raises(ExecTransportError):
        await session.pty_exec_start(f"exec {sleeper}", yield_time_s=0.3)
    assert await _none_running(sleeper)
    assert _inner(session)._pty_unconfirmed == {}


async def test_lost_start_whose_kill_fails_is_ended_by_terminate_all(
    session: SandboxSession, fake: FakePrized
) -> None:
    fake.lose("POST", EXEC, command="mkfifo")
    fake.script(
        "POST",
        EXEC,
        httpx.Response(502, json={"error": "sandbox_unreachable"}),
        command="task/*/children",
    )
    sleeper = _sleeper()
    with pytest.raises(ExecTransportError):
        await session.pty_exec_start(f"exec {sleeper}", yield_time_s=0.3)
    assert len(_inner(session)._pty_unconfirmed) == 1  # still tracked
    await session.pty_terminate_all()
    assert _inner(session)._pty_unconfirmed == {}
    assert await _none_running(sleeper)


async def test_a_kill_that_arrives_before_its_start_stops_the_start(
    session: SandboxSession,
) -> None:
    inner = _inner(session)
    entry = PtyProcess(
        dir=f"{PTY_ROOT}/{inner.state.session_id.hex}/late-{uuid.uuid4().hex}", tty=False
    )
    await inner._terminate_pty_processes([entry])  # the kill came first
    sleeper = _sleeper()
    started = await inner._run(
        ["bash", "-c", PTY_START, "bash", entry.dir, f"exec {sleeper}", "0"], timeout=30
    )
    assert not started.ok()
    assert await _none_running(sleeper)


async def test_input_that_cannot_be_delivered_is_an_error(session: SandboxSession) -> None:
    started = await session.pty_exec_start("sleep 30", tty=True, yield_time_s=0.3)
    assert started.process_id is not None
    _block_input(_inner(session)._pty_processes[started.process_id].dir)
    with pytest.raises(ExecTransportError) as caught:
        await session.pty_write_stdin(session_id=started.process_id, chars="lost\n")
    assert caught.value.context["reason"] == "stdin_not_delivered"


async def test_input_to_a_process_that_exited_returns_its_exit(session: SandboxSession) -> None:
    started = await session.pty_exec_start("sleep 0.3; exit 3", tty=True, yield_time_s=0.05)
    assert started.process_id is not None
    process_dir = _inner(session)._pty_processes[started.process_id].dir
    await asyncio.sleep(0.6)
    _block_input(process_dir)
    update = await session.pty_write_stdin(session_id=started.process_id, chars="late\n")
    assert update.process_id is None
    assert update.exit_code == 3


async def test_concurrent_polls_return_each_byte_once(session: SandboxSession) -> None:
    script = "for i in $(seq 1 40); do echo line$i; sleep 0.02; done"
    started = await session.pty_exec_start(script, yield_time_s=0.1)
    assert started.process_id is not None
    output = started.output
    done = False
    while not done:
        updates = await asyncio.gather(
            session.pty_write_stdin(session_id=started.process_id, chars="", yield_time_s=0.3),
            session.pty_write_stdin(session_id=started.process_id, chars="", yield_time_s=0.3),
        )
        for update in updates:
            output += update.output
            done = done or update.process_id is None
    assert output == b"".join(f"line{i}\n".encode() for i in range(1, 41))
