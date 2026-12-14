#!/usr/bin/env python3
"""Build a small Linux root disk for the THLink acceptance suite without root.

This creates a new partitioned ext4 disk from host userspace tools, their ELF
libraries and a static init/readfile helper. It does not open an existing disk
image. The selected kernel and the acceptance executable are supplied to the
normal full-system runner; neither is modified or installed in this image.
"""

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
INIT_SOURCE = r'''// Minimal Linux PID 1 and immediate MMIO readfile utility.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#if !defined(__x86_64__)
#error This acceptance image requires an x86-64 host and guest.
#endif

static unsigned char *operations;

static void map_operations(void)
{
    int fd = open("/dev/mem", O_RDWR | O_SYNC | O_CLOEXEC);
    if (fd < 0) { perror("THLINK_MINIMAL: open /dev/mem"); exit(2); }
    operations = mmap(NULL, 65536, PROT_READ | PROT_WRITE, MAP_SHARED,
                      fd, UINT64_C(0xffff0000));
    close(fd);
    if (operations == MAP_FAILED) {
        perror("THLINK_MINIMAL: mmap m5 operations"); exit(2);
    }
}

static uint64_t read_chunk(void *buffer, uint64_t size, uint64_t offset)
{
    uint64_t result;
    __asm__ volatile("movq (%4),%0" : "=a"(result) :
                     "D"(buffer), "S"(size), "d"(offset),
                     "r"(operations + 0x5000) : "memory");
    return result;
}

static void simulator_exit(unsigned failed)
{
    uint64_t ignored;
    __asm__ volatile("movq (%3),%0" : "=a"(ignored) :
                     "D"(UINT64_C(0)), "S"((uint64_t)failed),
                     "r"(operations + (failed ? 0x2200 : 0x2100)) : "memory");
    (void)ignored;
    for (volatile unsigned i = 0; i < 1024; ++i)
        __asm__ volatile("pause" ::: "memory");
}

static int copy_readfile(int fd)
{
    unsigned char buffer[65536];
    uint64_t offset = 0;
    // The virtual copy in m5 readfile requires physically present pages.
    memset(buffer, 0, sizeof(buffer));
    for (;;) {
        uint64_t count = read_chunk(buffer, sizeof(buffer), offset);
        if (!count) return offset ? 0 : 2;
        if (count > sizeof(buffer) || offset + count > 128 * 1024 * 1024) {
            fprintf(stderr, "THLINK_MINIMAL: invalid readfile length\n");
            return 2;
        }
        size_t written = 0;
        while (written < count) {
            ssize_t result = write(fd, buffer + written, count - written);
            if (result < 0 && errno == EINTR) continue;
            if (result <= 0) { perror("THLINK_MINIMAL: write readfile"); return 2; }
            written += result;
        }
        offset += count;
    }
}

static void mount_filesystem(const char *kind, const char *target,
                             const char *options)
{
    if (mount(kind, target, kind, MS_NOSUID, options) && errno != EBUSY) {
        perror(target);
        exit(2);
    }
}

int main(int argc, char **argv)
{
    if (argc == 2 && (!strcmp(argv[1], "readfile") || !strcmp(argv[1], "exit"))) {
        map_operations();
        if (!strcmp(argv[1], "readfile")) return copy_readfile(STDOUT_FILENO);
        simulator_exit(0);
        return 0;
    }
    if (getpid() != 1) {
        fprintf(stderr, "usage: m5 readfile|exit; /init must be PID 1\n");
        return 2;
    }
    mount_filesystem("devtmpfs", "/dev", "mode=0755");
    int console = open("/dev/console", O_RDWR);
    if (console >= 0) {
        for (int fd = 0; fd < 3; ++fd) dup2(console, fd);
        if (console > 2) close(console);
    }
    mount_filesystem("proc", "/proc", NULL);
    mount_filesystem("sysfs", "/sys", NULL);
    mount_filesystem("tmpfs", "/run", "mode=0755,size=16m");
    mount_filesystem("tmpfs", "/tmp", "mode=1777,size=32m");
    setenv("PATH", "/sbin:/usr/sbin:/bin:/usr/bin", 1);
    setenv("HOME", "/root", 1);
    setenv("LANG", "C", 1);
    setenv("LC_ALL", "C", 1);
    setenv("TERM", "linux", 1);
    printf("THLINK_MINIMAL_INIT: Linux PID 1 mounted proc/sys/devtmpfs\n");
    fflush(stdout);
    map_operations();
    const char *script = "/run/THLink-readfile.sh";
    int output = open(script, O_WRONLY | O_CREAT | O_TRUNC, 0700);
    if (output < 0) { perror(script); simulator_exit(2); return 2; }
    int copied = copy_readfile(output);
    close(output);
    if (copied) { simulator_exit(2); return 2; }
    pid_t child = fork();
    if (child == 0) {
        execl("/bin/bash", "bash", script, (char *)NULL);
        perror("THLINK_MINIMAL: exec bash"); _exit(2);
    }
    if (child < 0) { perror("THLINK_MINIMAL: fork"); simulator_exit(2); return 2; }
    int status = 0;
    while (waitpid(child, &status, 0) < 0 && errno == EINTR) {}
    // A normal acceptance run stops in its explicit completion exit before
    // the shell returns. Returning here means setup or execution failed.
    fprintf(stderr, "THLINK_MINIMAL: guest shell returned status=%d\n", status);
    simulator_exit(2);
    for (;;) pause();
}
'''


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def tool(name):
    value = shutil.which(name)
    if not value:
        raise RuntimeError(f"required host tool is missing: {name}")
    return Path(value)


def run(command, **kwargs):
    subprocess.run([str(item) for item in command], check=True, **kwargs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outdir", type=Path,
                        default=REPO / "output/validation/THLink-minimal-image")
    parser.add_argument("--kernel", type=Path, required=True,
                        help="unmodified kernel used for this acceptance run; recorded in manifest")
    parser.add_argument("--size-mib", type=int, default=64)
    parser.add_argument("--compiler", default="cc")
    parser.add_argument("--bash", type=Path, default=Path("/bin/bash"))
    parser.add_argument("--numactl", type=Path, default=Path("/usr/bin/numactl"))
    args = parser.parse_args()
    if args.size_mib < 32 or args.size_mib > 2048:
        parser.error("size-mib must be between 32 and 2048")
    for name in ("kernel", "bash", "numactl"):
        path = getattr(args, name).resolve()
        if not path.is_file():
            parser.error(f"file does not exist: {path}")
        setattr(args, name, path)
    outdir = args.outdir.resolve()
    if outdir.exists():
        parser.error(f"output directory already exists; choose a new directory: {outdir}")
    try:
        mkfs = tool("mke2fs")
        debugfs = tool("debugfs")
        ldd = tool("ldd")
        compiler = tool(args.compiler)
        executables = {
            "/bin/bash": args.bash,
            "/usr/bin/numactl": args.numactl,
            **{f"/usr/bin/{name}": tool(name)
               for name in ("base64", "sha256sum", "chmod", "uname")},
        }
        outdir.mkdir(parents=True)
        root = outdir / "rootfs"
        for directory in ("bin", "sbin", "usr/bin", "usr/sbin", "dev", "proc",
                          "sys", "run", "tmp", "root", "etc", "lib", "lib64"):
            (root / directory).mkdir(parents=True, exist_ok=True)
        (root / "tmp").chmod(0o1777)
        (root / "root").chmod(0o700)
        dependencies = {}

        def copy_file(source, destination):
            source = source.resolve()
            target = root / destination.lstrip("/")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            dependencies[destination] = {"source": str(source),
                                         "bytes": source.stat().st_size,
                                         "sha256": digest(source)}

        for destination, source in executables.items():
            copy_file(source, destination)
            result = subprocess.run([str(ldd), str(source)], check=True,
                                    capture_output=True, text=True)
            for dependency in re.findall(r"(?:=>\s+)?(/[^\s()]+)", result.stdout):
                path = Path(dependency)
                if path.is_file() and dependency not in dependencies:
                    copy_file(path, dependency)
        (root / "bin/sh").symlink_to("bash")
        (root / "dev/fd").symlink_to("/proc/self/fd")
        (root / "dev/stdin").symlink_to("/proc/self/fd/0")
        (root / "dev/stdout").symlink_to("/proc/self/fd/1")
        (root / "dev/stderr").symlink_to("/proc/self/fd/2")
        (root / "etc/passwd").write_text("root:x:0:0:root:/root:/bin/bash\n")
        (root / "etc/group").write_text("root:x:0:\n")
        (root / "etc/nsswitch.conf").write_text("passwd: files\ngroup: files\nhosts: files\n")
        init_source = outdir / "minimal_init.c"
        init_source.write_text(INIT_SOURCE)
        run([compiler, "-O2", "-static", "-std=c11", "-Wall", "-Wextra", "-Werror",
             init_source, "-o", root / "init"])
        (root / "sbin/m5").symlink_to("/init")
        # Partition 1 follows the existing board's /dev/sda1 convention.
        image_bytes = args.size_mib * 1024 * 1024
        offset = 1024 * 1024
        partition_bytes = image_bytes - 2 * offset
        partition = outdir / "root.ext4"
        with partition.open("wb") as stream:
            stream.truncate(partition_bytes)
        run([mkfs, "-q", "-F", "-t", "ext4", "-b", "4096", "-I", "256",
             "-L", "THLinkTest", "-E", "root_owner=0:0,lazy_itable_init=0,lazy_journal_init=0",
             "-d", root, partition])
        commands = ["cd /dev"]
        for name, major, minor, mode in (
                ("console", 5, 1, "020600"), ("null", 1, 3, "020666"),
                ("zero", 1, 5, "020666"), ("mem", 1, 1, "020600"),
                ("random", 1, 8, "020666"), ("urandom", 1, 9, "020666"),
                ("tty", 5, 0, "020666")):
            commands += [f"mknod {name} c {major} {minor}",
                         f"set_inode_field {name} mode {mode}"]
        commands.append("cd /")
        for path in (root, *sorted(root.rglob("*"))):
            relative = "/" + str(path.relative_to(root)) if path != root else "/"
            commands += [f"set_inode_field {relative} uid 0",
                         f"set_inode_field {relative} gid 0"]
        command_file = outdir / "debugfs.commands"
        command_file.write_text("\n".join(commands) + "\n")
        with (outdir / "debugfs.log").open("w") as log:
            run([debugfs, "-w", "-f", command_file, partition], stdout=log, stderr=subprocess.STDOUT)
        disk = outdir / "THLink-acceptance.img"
        mbr = bytearray(512)
        mbr[446:462] = struct.pack("<B3sB3sII", 0, b"\xfe\xff\xff", 0x83,
                                   b"\xfe\xff\xff", offset // 512, partition_bytes // 512)
        mbr[510:512] = b"\x55\xaa"
        with disk.open("wb") as output, partition.open("rb") as source:
            output.truncate(image_bytes)
            output.seek(0)
            output.write(mbr)
            position = offset
            for block in iter(lambda: source.read(1024 * 1024), b""):
                if block.strip(b"\0"):
                    output.seek(position)
                    output.write(block)
                position += len(block)
        compressed = disk.with_suffix(".img.gz")
        with disk.open("rb") as source, compressed.open("wb") as output:
            with gzip.GzipFile(filename=disk.name, mode="wb", fileobj=output,
                               compresslevel=1, mtime=0) as archive:
                shutil.copyfileobj(source, archive)
        manifest = {
            "purpose": "Independent small Linux userspace for the same full-system acceptance cases",
            "kernel": {"path": str(args.kernel), "sha256": digest(args.kernel)},
            "disk": {"path": str(disk), "bytes": disk.stat().st_size, "sha256": digest(disk)},
            "compressed_disk": {"path": str(compressed), "bytes": compressed.stat().st_size,
                                "sha256": digest(compressed)},
            "partition_offset_bytes": offset,
            "partition_bytes": partition_bytes,
            "filesystem": "ext4",
            "kernel_arguments": ["init=/init", "rootfstype=ext4"],
            "compiler": str(compiler),
            "init_source_sha256": digest(init_source),
            "userspace_files": dependencies,
        }
        (outdir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        print(f"Disk: {disk} ({disk.stat().st_size} bytes)")
        print(f"Transfer: {compressed} ({compressed.stat().st_size} bytes)")
        print(f"Manifest: {outdir / 'manifest.json'}")
        print("Run the normal acceptance runner with --disk-image above and "
              "--kernel-arg init=/init --kernel-arg rootfstype=ext4")
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
