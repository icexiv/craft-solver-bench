import os, pty, select, subprocess, sys, time

bin_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "target/release/crafty")
cmd = [bin_path, "100", "5000", "5000", "650", "-i", "100000", "-s", "25", "--seed", "42"]
master, slave = pty.openpty()
t0 = time.perf_counter()
p = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave, close_fds=True)
os.close(slave)
buf = b""
stage = 0
while True:
    r, _, _ = select.select([master], [], [], 0.1)
    if r:
        try:
            chunk = os.read(master, 4096)
        except OSError:
            break
        if not chunk:
            break
        buf += chunk
        text = buf.decode("utf-8", "ignore")
        if stage == 0 and "recipe level?" in text:
            os.write(master, b"\r")
            stage = 1
        elif stage == 1 and "recipe?" in text:
            os.write(master, b"\r")
            stage = 2
        elif stage == 2 and "continue manually?" in text:
            os.write(master, b"n\r")
            stage = 3
    if p.poll() is not None and not r:
        break
os.close(master)
rc = p.wait()
text = buf.decode("utf-8", "ignore")
for line in text.splitlines():
    if any(k in line for k in ["player stats", "✔ recipe?", "completed in", "step ", "actions taken", "/ac "]):
        print(line.strip())
sys.exit(rc)
