# Running the experiments: instructions for the operator

Thank you for running these experiments. You fill in one file, run one command, and send back one zip.
The script checks the machines first and stops with a clear message if something is missing.
`EXPERIMENT_PROTOCOL.md` explains what is measured and why, if you want to know more.

## 1. Machines

| Role | Number | Requirements |
|---|---|---|
| Client | 1 | Linux, Python 3.9 or newer, `git`, `curl`, `iperf3`. This is where you run the command. It must not be one of the servers. |
| Servers | 7 | Same model, Linux, on the same switch as the client. Each with **2 data disks** (not the system disk), mounted at the same paths on every server. |

With fewer than 7 servers the script still runs, but skips the configuration that needs 7 (EC 5+2) and reports it.

**MinIO directly on the servers, or in Docker?** Set `minio_runtime` in `hosts.yaml` (step 8).
- `native` (default): the script copies the MinIO program to every server. No Docker is needed.
- `docker`: MinIO runs in a Docker container on every server, from a pinned image. No MinIO program is
  installed on the servers, but Docker is. Do the step marked **(Docker only)** below.

Use the same choice for the whole campaign: results from the two modes are labelled and must not be mixed.

## 2. One-time setup

Do these steps once. Replace `bench` with the user name you will use, and the addresses with yours.

**On every server**

1. Install the tools:
   ```bash
   sudo apt install -y iperf3 fio chrony iptables
   ```
   On other Linux versions, install the same packages with the system's package manager. `chrony` keeps
   the clocks in step.
2. Mount the two data disks, for example at `/mnt/disk1` and `/mnt/disk2`, and make them writable by
   the user:
   ```bash
   sudo chown bench: /mnt/disk1 /mnt/disk2
   ```
   The benchmark only writes inside `/mnt/diskN/minio-bench-data`.
3. Allow the user to run exactly two commands as root without a password. These are needed to clear the
   page cache and to block the network during the failure test:
   ```bash
   echo 'bench ALL=(root) NOPASSWD: /usr/sbin/iptables, /usr/bin/tee /proc/sys/vm/drop_caches' | sudo tee /etc/sudoers.d/minio-bench
   sudo chmod 440 /etc/sudoers.d/minio-bench
   ```
   Check the paths with `command -v iptables tee`. If they differ, use those paths. If this is not
   allowed, run with `--no-sudo` instead. The script then skips the cold reads and the network failure,
   and records that it did.
4. Make sure ports 9000 and 9001 are free and not blocked by a firewall between the machines.
5. **(Docker only)** Install Docker Engine on every server (Linux, not Docker Desktop), start it, and let the
   login user use it without `sudo`:
   ```bash
   sudo apt install -y docker.io
   sudo usermod -aG docker bench
   ```
   Log out and in again, then check `docker run --rm hello-world` as that user. The servers must be able to
   pull the MinIO image (the script does it). If they have no internet access, on a machine that has it run
   `docker pull <image>` and `docker save <image> | gzip > minio.tar.gz` (the image name is the `image` line in
   `configs.json`), copy the file to each server and run `gunzip -c minio.tar.gz | docker load` there.

**On the client**

6. Install the tools:
   ```bash
   sudo apt install -y python3 python3-venv git curl iperf3 chrony
   ```
7. Create an SSH key and copy it to every server, so the client can log in without a password:
   ```bash
   ssh-keygen -t ed25519
   ssh-copy-id bench@192.168.10.1
   ```
   Repeat `ssh-copy-id` for every server. Then check that `ssh bench@192.168.10.1 true` works without
   asking anything.
8. Unpack the package. Copy the settings file, fill in your machines, and set `minio_runtime` to `native` or
   `docker`:
   ```bash
   cp hosts.example.yaml hosts.yaml
   nano hosts.yaml
   ```

## 3. Run

1. **Check run (about 30 to 60 minutes).** It runs every experiment once in a short form:
   ```bash
   ./run_everything.sh --quick
   ```
   If it ends with `ALL DONE`, the setup works. If it stops, read the message, fix the problem and run
   the same command again.
2. **Full run (about 10 to 12 hours, best overnight):**
   ```bash
   ./run_everything.sh --new
   ```
   `--new` starts a fresh run, so the check run is not mixed with the real one.

**While it runs**
- Do not use the machines, and do not run anything else on them.
- Do not change the network, reboot, or update the machines.
- Keep the client awake. Use `tmux` or `screen`, so the run continues if your SSH session to the client
  drops.

**If it stops or is interrupted** (power cut, Ctrl-C, network problem), run the same command again
without `--new`. It continues where it stopped. Finished parts are not repeated, and the partial files
of the interrupted part are kept.

**If some parts fail**, the run continues with the others and lists the failures at the end. They are
not repeated automatically, so nothing is rerun silently. Send the zip anyway. If asked, you can try
them again with `./run_everything.sh --retry-failed`. The old files are kept.

## 4. What to send back

At the end the script prints one line like `Send this file back: results/<run>.zip`. Send:
1. that zip file, and the `.sha256` file next to it;
2. a short note on anything unusual: a machine that rebooted, someone using a machine, a change you
   made, a message you did not understand.

The zip already contains:
- the hardware record of every machine;
- the network and disk baseline;
- every raw result and every log;
- the exact code version and the settings used.

## 5. After the experiments

Remove the sudo rule:
```bash
sudo rm /etc/sudoers.d/minio-bench
```
Then delete the data folders:
```bash
rm -rf /mnt/disk*/minio-bench-data ~/minio-bench
```
**(Docker only)** Also remove the container and, if you like, the image: `docker rm -f mb-minio; docker image rm <image>`.

## Common messages

| Message | What to do |
|---|---|
| `cannot run commands` on a server | SSH login without a password does not work for that server (step 7). |
| `drive ... does not exist or is not writable` | Mount the disk and run `chown` (step 2). |
| `drive ... is on the system disk` | Use a separate data disk. This is a warning, but it makes the results less useful. |
| `passwordless sudo ... is not available` | Step 3, or run with `--no-sudo`. |
| `clock differs from the client` | Turn on chrony (`sudo systemctl enable --now chrony`) and wait a few minutes. |
| `configuration ec-5+2 will be skipped` | Fewer than 7 servers. That is fine if no more machines are available. |
| `Docker does not work for user ...` | **(Docker only)** Step 5: install Docker and add the user to the `docker` group, then log in again. |
| `Docker runs ..., but Linux is needed` | **(Docker only)** Use Docker Engine on Linux, not Docker Desktop. |
| `no MinIO binary for ...` | The client could not download MinIO. Check internet access on the client, then run `tools/get_binaries.sh`. |
