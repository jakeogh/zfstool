#!/usr/bin/env python3

import os
import stat
from pathlib import Path
from signal import SIG_DFL
from signal import SIGPIPE
from signal import signal

import click
import hs
from asserttool import ic
from asserttool import icp
from asserttool import maxone
from click_auto_help import AHGroup
from clicktool import click_add_options
from clicktool import click_global_options
from clicktool import tvic
from devicetool import get_block_device_size
from devicetool import path_is_block_special
from eprint import eprint
from itertool import grouper
from mounttool import block_special_path_is_mounted
from mounttool import path_is_mounted
from timestamptool import get_timestamp

from .autobackup import autobackup_cli
from .autobackup import hold_tags
from .autobackup import snapshot_index

signal(SIGPIPE, SIG_DFL)

_zfs = hs.Command("zfs")
_zpool = hs.Command("zpool")
_ssh = hs.Command("ssh")

ASHIFT_HELP = """9: 1<<9 == 512
10: 1<<10 == 1024
11: 1<<11 == 2048
12: 1<<12 == 4096
13: 1<<13 == 8192"""

RAID_LIST = [
    "disk",
    "mirror",
    "raidz1",
    "raidz2",
    "raidz3",
    "raidz10",
    "raidz50",
    "raidz60",
]

ROOT_DATASET = "ROOT/gentoo"
# rebuilt or refetched on demand: outside the boot environment, and kept out
# of backups by autobackup:<job>=false on this container
SCRATCH_DATASET = "scratch"
SCRATCH_DATASETS: tuple[tuple[str, Path, tuple[str, ...]], ...] = (
    ("portage", Path("/var/tmp/portage"), ()),
    # tarballs, nearly all compressed already, written once and read whole
    ("distfiles", Path("/var/cache/distfiles"), ("recordsize=1M",)),
)

# -R alone sets cachefile=none; named explicitly, the cache is written where
# the installed system expects it too, so the caller can copy the file
# across once the target tree exists
ROOT_POOL_PROPERTIES = ("autotrim=on", "cachefile=/etc/zfs/zpool.cache")
# lz4 and fletcher4 for speed: under zfs's block rules, on binaries,
# libraries, objects, headers and source, zstd-3 took 3.4x lz4's cpu to
# write and 2.8x to read back for 20% less space, and blake3's collision
# resistance serves only dedup and nopwrite. Defaults are set here anyway:
# zfs-autobackup sends with -p, so the pool root's local values travel to
# its backup copies, which would otherwise inherit from the backup host.
ROOT_FS_PROPERTIES = (
    "mountpoint=none",
    "atime=off",
    "compression=lz4",
    "checksum=fletcher4",
    "xattr=sa",
    "acltype=posixacl",
    "copies=1",
    "dedup=off",
    "sharenfs=off",
    "sharesmb=off",
    "utf8only=off",
)
DATA_POOL_PROPERTIES = ("listsnapshots=on",)
DATA_FS_PROPERTIES = (
    "mountpoint=none",
    "atime=off",
    "compression=zstd",
    "copies=1",
    "xattr=off",
    "sharenfs=off",
    "sharesmb=off",
    "dedup=off",
    "utf8only=off",
    "setuid=off",
)
DATA_ENCRYPTION_PROPERTIES = (
    "encryption=aes-256-gcm",
    "keyformat=passphrase",
    # zpool create prompts for the passphrase itself
    "keylocation=prompt",
    "pbkdf2iters=560000",
    "checksum=blake3",
)


def root_dataset(pool_name: str) -> str:
    return f"{pool_name}/{ROOT_DATASET}"


def vdev_layout(devices: tuple[Path, ...], *, raid: str, raid_group_size: int) -> list[str]:
    assert raid_group_size >= 1
    assert len(devices) >= raid_group_size
    if len(devices) == 1:
        assert raid == "disk"
        return [devices[0].as_posix()]
    assert raid in {"mirror", "raidz3"}
    assert raid_group_size >= 2
    if raid == "raidz3":
        assert len(devices) % 2 == 0
    if len(devices) == 2:
        assert raid == "mirror"
        return ["mirror", *(_device.as_posix() for _device in devices)]
    if raid_group_size == 2:  # striped mirror raid10
        assert raid == "mirror"
        assert len(devices) % 2 == 0
        vdev: list[str] = []
        for pair in grouper(devices, 2):
            vdev += ["mirror", *(_device.as_posix() for _device in pair)]
        return vdev
    if raid_group_size == 4:
        raise NotImplementedError("raid_group_size=4: undecided between a 4x mirror and a 2x2 mirror")
    if raid_group_size in {8, 16}:
        return [raid, *(_device.as_posix() for _device in devices)]
    if raid != "mirror":
        raise ValueError(f"unknown mode: raid={raid} raid_group_size={raid_group_size}")
    return ["mirror", *(_device.as_posix() for _device in devices)]


def _assert_vdev_devices(devices: tuple[Path, ...]) -> None:
    for device in devices:
        assert path_is_block_special(device, symlink_ok=True), f"{device} is not a block device"
        assert not block_special_path_is_mounted(device), f"{device} is mounted"


def zpool_create(
    *,
    pool_name: str,
    vdev: list[str],
    ashift: None | int,
    pool_properties: tuple[str, ...],
    fs_properties: tuple[str, ...],
    force: bool,
    altroot: None | Path,
    simulate: bool,
) -> None:
    # no feature@ options: without -d, zpool create enables every feature
    # the module supports
    assert len(pool_name) > 2
    args = ["create"]
    if force:
        args.append("-f")
    if ashift is not None:
        assert 9 <= ashift <= 16
        eprint(f"using block size: {1 << ashift} (ashift={ashift})")
        args += ["-o", f"ashift={ashift}"]
    for prop in pool_properties:
        args += ["-o", prop]
    for prop in fs_properties:
        args += ["-O", prop]
    if altroot is not None:
        args += ["-R", altroot.as_posix()]
    args += [pool_name, *vdev]
    icp(args)
    if simulate:
        return
    # https://raw.githubusercontent.com/ryao/zfs-overlay/master/zfs-install
    hs.Command("modprobe")("zfs")
    _zpool(*args, _fg=True)


def create_root_scratch_datasets(*, pool_name: str, mount_point: Path) -> None:
    """The root pool's scratch datasets, mounted under mount_point, the
    pool's altroot. Each takes over the directory at its mountpoint, keeping
    its owner and mode. The stage3 unpack requires an empty root, so these
    are made after it."""
    container = f"{pool_name}/{SCRATCH_DATASET}"
    _zfs("create", "-o", "canmount=off", "-o", "mountpoint=none", container, _fg=True)
    for name, mountpoint, properties in SCRATCH_DATASETS:
        dataset = f"{container}/{name}"
        directory = mount_point / mountpoint.relative_to("/")
        covered = directory.stat() if directory.exists() else None
        if covered is not None:
            assert not any(directory.iterdir()), f"{directory} is not empty; {dataset} would hide it"
        options = [_arg for _prop in properties for _arg in ("-o", _prop)]
        _zfs("create", "-o", f"mountpoint={mountpoint.as_posix()}", *options, dataset, _fg=True)
        assert path_is_mounted(directory), f"{dataset} is not mounted at {directory}"
        if covered is not None:
            os.chown(directory, covered.st_uid, covered.st_gid)
            os.chmod(directory, stat.S_IMODE(covered.st_mode))
        eprint(f"zfs scratch: {dataset} mounted at {directory.as_posix()}")


def mount_root_pool(pool_name: str) -> None:
    """Mount an imported root pool under its altroot: the boot environment
    first, since the scratch datasets mount inside it."""
    _zfs("mount", root_dataset(pool_name), _fg=True)
    for name, _mountpoint, _properties in SCRATCH_DATASETS:
        _zfs("mount", f"{pool_name}/{SCRATCH_DATASET}/{name}", _fg=True)


def zpool_is_imported(zpool: str) -> bool:
    for line in str(_zpool("list")).splitlines()[1:]:
        _pool = line.strip().split(" ")[0]
        icp(_pool)
        if _pool == zpool:
            return True
    return False


@click.group(no_args_is_help=True, cls=AHGroup)
@click_add_options(click_global_options)
@click.pass_context
def cli(
    ctx: click.Context,
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
) -> None:
    tty, verbose = tvic(
        ctx=ctx,
        verbose=verbose,
        verbose_inf=verbose_inf,
        ic=ic,
    )


@cli.command()
@click_add_options(click_global_options)
@click.pass_context
def zfs_check_mountpoints(
    ctx: click.Context,
    *,
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
) -> None:
    tty, verbose = tvic(
        ctx=ctx,
        verbose=verbose,
        verbose_inf=verbose_inf,
        ic=ic,
    )

    mountpoints = str(_zfs("get", "mountpoint"))
    ic(mountpoints)

    for line in mountpoints.splitlines()[1:]:
        line = " ".join(line.split())
        ic(line)
        zfs_path = line.split(" mountpoint ", maxsplit=1)[0]
        mountpoint = line.split(" mountpoint ")[1]
        if mountpoint.startswith("none"):
            continue
        if mountpoint.startswith("-"):  # snapshot
            assert "@" in zfs_path
            continue
        assert mountpoint.startswith("/")
        mountpoint = mountpoint.split(" ")[0]
        ic(zfs_path, mountpoint)
        assert zfs_path == mountpoint[1:]


@cli.command()
@click.argument(
    "devices",
    required=True,
    nargs=-1,
    type=click.Path(
        exists=False,
        dir_okay=False,
        file_okay=True,
        allow_dash=False,
        path_type=Path,
    ),
)
@click.option("--force", is_flag=True, required=False)
@click.option(
    "--raid",
    is_flag=False,
    required=True,
    type=click.Choice(RAID_LIST),
)
@click.option(
    "--raid-group-size",
    is_flag=False,
    required=True,
    type=int,
)
@click.option(
    "--pool-name",
    is_flag=False,
    required=True,
    type=str,
)
@click.option(
    "--ashift",
    is_flag=False,
    required=True,
    type=int,
    help=ASHIFT_HELP,
)
@click.option(
    "--mount-point",
    is_flag=False,
    required=True,
    type=click.Path(
        exists=True,
        dir_okay=True,
        file_okay=False,
        allow_dash=False,
        path_type=Path,
    ),
)
@click_add_options(click_global_options)
@click.pass_context
def write_zfs_root_filesystem_on_devices(
    ctx: click.Context,
    *,
    devices: tuple[Path, ...],
    force: bool,
    raid: str,
    raid_group_size: int,
    pool_name: str,
    ashift: int,
    mount_point: Path,
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
) -> None:
    """Create the root pool and its boot dataset, mounted under mount_point.

    The pool is imported with mount_point as altroot: every dataset created
    here mounts beneath it now and at its stated mountpoint once the
    installed system boots. The devices are the vdevs, whole disks or
    partitions alike; on a disk that also carries the boot partitions they
    are partitions. The scratch datasets follow the stage3 unpack, from
    create_root_scratch_datasets.
    """
    tty, verbose = tvic(
        ctx=ctx,
        verbose=verbose,
        verbose_inf=verbose_inf,
        ic=ic,
    )
    devices = tuple(Path(_device) for _device in devices)
    _assert_vdev_devices(devices)
    zpool_create(
        pool_name=pool_name,
        vdev=vdev_layout(devices, raid=raid, raid_group_size=raid_group_size),
        ashift=ashift,
        pool_properties=ROOT_POOL_PROPERTIES,
        fs_properties=ROOT_FS_PROPERTIES,
        force=force,
        altroot=mount_point,
        simulate=False,
    )

    # canmount=noauto: the initramfs mounts the boot dataset, so zfs mount -a
    # at boot leaves it alone, and so does the altroot import here until it
    # is mounted by name
    root = root_dataset(pool_name)
    _zfs("create", "-o", "mountpoint=none", root.rpartition("/")[0], _fg=True)
    _zfs("create", "-o", "mountpoint=/", "-o", "canmount=noauto", root, _fg=True)
    _zpool("set", f"bootfs={root}", pool_name, _fg=True)
    _zfs("mount", root, _fg=True)
    eprint(f"zfs root: {root} mounted at {mount_point.as_posix()}")


@cli.command()
@click.argument(
    "devices",
    required=True,
    nargs=-1,
    type=str,
)
@click.option("--force", is_flag=True, required=False)
@click.option("--simulate", is_flag=True, required=False)
@click.option("--skip-checks", is_flag=True, required=False)
@click.option(
    "--raid",
    is_flag=False,
    required=True,
    type=click.Choice(RAID_LIST),
)
@click.option(
    "--raid-group-size",
    is_flag=False,
    required=True,
    type=int,
)
@click.option(
    "--pool-name",
    is_flag=False,
    required=True,
    type=str,
)
@click.option(
    "--ashift",
    is_flag=False,
    required=False,
    type=int,
    help=ASHIFT_HELP,
)
@click.option("--encrypt", is_flag=True)
@click_add_options(click_global_options)
@click.pass_context
def create_zfs_pool(
    ctx: click.Context,
    *,
    devices: tuple[str, ...],
    force: bool,
    simulate: bool,
    skip_checks: bool,
    raid: str,
    raid_group_size: int,
    pool_name: str,
    ashift: None | int,
    verbose_inf: bool,
    dict_output: bool,
    encrypt: bool,
    verbose: bool = False,
) -> None:
    tty, verbose = tvic(
        ctx=ctx,
        verbose=verbose,
        verbose_inf=verbose_inf,
        ic=ic,
    )

    _devices: tuple[Path, ...] = tuple(Path(_device) for _device in devices)

    if simulate:
        skip_checks = True

    for device in _devices:
        if not device.name.startswith(("nvme", "mmcblk", "wwn-")):
            assert not device.name[-1].isdigit()

    if not skip_checks:
        _assert_vdev_devices(_devices)
        first_device_size = get_block_device_size(_devices[0])
        for device in _devices:
            assert get_block_device_size(device) == first_device_size

    zpool_create(
        pool_name=pool_name,
        vdev=vdev_layout(_devices, raid=raid, raid_group_size=raid_group_size),
        ashift=ashift,
        pool_properties=DATA_POOL_PROPERTIES,
        fs_properties=DATA_FS_PROPERTIES + (DATA_ENCRYPTION_PROPERTIES if encrypt else ("checksum=fletcher4",)),
        force=force,
        altroot=None,
        simulate=simulate,
    )


@cli.command()
@click.argument("pool", required=True, nargs=1)
@click.argument("name", required=True, nargs=1)
@click.option(
    "--simulate",
    is_flag=True,
)
@click_add_options(click_global_options)
@click.pass_context
def zfs_filesystem_destroy(
    ctx: click.Context,
    pool: str,
    name: str,
    simulate: bool,
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
) -> None:
    tty, verbose = tvic(
        ctx=ctx,
        verbose=verbose,
        verbose_inf=verbose_inf,
        ic=ic,
    )

    assert "/" not in pool
    assert not name.startswith("/")
    assert len(pool.split()) == 1
    assert len(name.split()) == 1
    assert len(name) > 2
    destroy_command = _zfs.rebake("destroy", f"{pool}/{name}")
    if simulate:
        print(destroy_command)
        return
    destroy_command(_fg=True)


@cli.command()
@click.argument("pool", required=True, nargs=1)
@click.argument("name", required=True, nargs=1)
@click.option(
    "--simulate",
    is_flag=True,
)
@click.option(
    "--encrypt",
    is_flag=True,
)
@click.option(
    "--nfs-subnet",
    type=str,
)
@click.option(
    "--exec",
    "exe",
    is_flag=True,
)
@click.option(
    "--nomount",
    is_flag=True,
)
@click.option(
    "--reservation",
    type=str,
)
@click_add_options(click_global_options)
@click.pass_context
def create_zfs_filesystem(
    ctx: click.Context,
    pool: str,
    name: str,
    simulate: bool,
    encrypt: bool,
    nfs_subnet: str,
    exe: bool,
    nomount: bool,
    verbose_inf: bool,
    reservation: str,
    dict_output: bool,
    verbose: bool = False,
) -> None:
    tty, verbose = tvic(
        ctx=ctx,
        verbose=verbose,
        verbose_inf=verbose_inf,
        ic=ic,
    )

    assert "/" not in pool
    assert not name.startswith("/")
    assert len(pool.split()) == 1
    assert len(name.split()) == 1
    assert len(name) > 1

    zfs_create_args = ["create", "-o", "setuid=off", "-o", "devices=off"]
    if encrypt:
        for prop in (
            "encryption=aes-256-gcm",
            "keyformat=passphrase",
            "keylocation=prompt",
        ):
            zfs_create_args += ["-o", prop]

    zfs_create_args += ["-o", "exec=on" if exe else "exec=off"]

    if reservation:
        zfs_create_args += ["-o", f"reservation={reservation}"]

    if not nomount:
        zfs_create_args += ["-o", f"mountpoint=/{pool}/{name}"]

    zfs_create_args.append(f"{pool}/{name}")

    if verbose or simulate:
        ic(zfs_create_args)

    if not simulate:
        _zfs(*zfs_create_args, _fg=True)

    if nfs_subnet:
        ctx.invoke(
            zfs_set_sharenfs,
            pool=pool,
            name=name,
            subnet=nfs_subnet,
            simulate=simulate,
        )


@cli.command()
@click.argument("path", required=True, nargs=1)
@click.option(
    "--simulate",
    is_flag=True,
)
@click_add_options(click_global_options)
@click.pass_context
def create_zfs_filesystem_snapshot(
    ctx: click.Context,
    *,
    path: str,
    simulate: bool,
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
) -> None:
    tty, verbose = tvic(
        ctx=ctx,
        verbose=verbose,
        verbose_inf=verbose_inf,
        ic=ic,
    )

    assert not path.startswith("/")
    assert len(path.split()) == 1
    assert len(path) > 3

    timestamp = str(int(float(get_timestamp())))
    snapshot_command = _zfs.rebake("snapshot", f"{path}@__{timestamp}")

    if verbose or simulate:
        ic(snapshot_command)

    if not simulate:
        snapshot_command()


@cli.command()
@click.argument("pool", required=True, nargs=1)
@click.argument("name", required=True, nargs=1)
@click.argument("subnet", required=True, nargs=1)
@click.option(
    "--no-root-write",
    is_flag=True,
)
@click.option(
    "--off",
    is_flag=True,
)
@click.option(
    "--simulate",
    is_flag=True,
)
@click_add_options(click_global_options)
@click.pass_context
def zfs_set_sharenfs(
    ctx: click.Context,
    *,
    pool: str,
    name: str,
    subnet: str,
    off: bool,
    no_root_write: bool,
    simulate: bool,
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
) -> None:
    tty, verbose = tvic(
        ctx=ctx,
        verbose=verbose,
        verbose_inf=verbose_inf,
        ic=ic,
    )
    maxone([off, no_root_write])

    filesystem = f"{pool}/{name}"

    assert not filesystem.startswith("/")
    assert len(filesystem.split()) == 1
    assert len(filesystem) > 2

    if verbose:
        eprint(str(_zfs("get", "sharenfs", filesystem)))

    if off:
        disable_nfs_command = _zfs.rebake("set", "sharenfs=off", filesystem)
        if simulate:
            print(disable_nfs_command)
        else:
            disable_nfs_command()
        return

    sharenfs_list = [
        "sync",
        "wdelay",
        "hide",
        "crossmnt",
        "secure",
        "no_all_squash",
        "no_subtree_check",
        "secure_locks",
        "mountpoint",
        "anonuid=65534",
        "anongid=65534",
        "sec=sys",
    ]
    # these cause zfs set sharenfs= to fail: acl, no_pnfs

    assert "/" in subnet
    sharenfs_list.append(f"rw={subnet}")

    if no_root_write:
        sharenfs_list.append("root_squash")
    else:
        sharenfs_list.append("no_root_squash")

    sharenfs_line = f"sharenfs={','.join(sharenfs_list)}"
    ic(sharenfs_line)

    zfs_command = _zfs.rebake("set", sharenfs_line, filesystem)
    if simulate:
        print({None: zfs_command} if dict_output else zfs_command, flush=True)
        return
    zfs_command(_fg=True)


@cli.command()
@click.argument("dataset", required=True, nargs=1)
@click.option("--ssh-target", is_flag=False, required=False, type=str)
@click.option("--simulate", is_flag=True)
@click_add_options(click_global_options)
@click.pass_context
def zfs_destroy_recursive(
    ctx: click.Context,
    *,
    dataset: str,
    ssh_target: None | str,
    simulate: bool,
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
) -> None:
    tty, verbose = tvic(
        ctx=ctx,
        verbose=verbose,
        verbose_inf=verbose_inf,
        ic=ic,
    )

    assert not dataset.startswith("/")
    assert "@" not in dataset
    assert len(dataset.split()) == 1
    assert "/" in dataset  # refuse to operate on a pool root

    index = snapshot_index(dataset, ssh_target)
    held = [f"{_dataset}@{_s.name}" for _dataset, _rows in index.items() for _s in _rows if _s.userrefs]
    tags = hold_tags(held, ssh_target) if held else {}

    for snapshot in sorted(tags):
        for tag in sorted(tags[snapshot]):
            if ssh_target:
                command = _ssh.rebake(ssh_target, "zfs", "release", tag, snapshot)
            else:
                command = _zfs.rebake("release", tag, snapshot)
            if simulate:
                print(command, flush=True)
                continue
            icp(command)
            command()

    if ssh_target:
        command = _ssh.rebake(ssh_target, "zfs", "destroy", "-r", dataset)
    else:
        command = _zfs.rebake("destroy", "-r", dataset)
    if simulate:
        print(command, flush=True)
        return
    icp(command)
    command(_fg=True)


cli.add_command(autobackup_cli)
