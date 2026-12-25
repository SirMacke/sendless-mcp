#!/usr/bin/env bash
# End-to-end check of the example systemd units. It changes system state
# (/opt, /etc, units, a group, the CA store), so run it only on a disposable
# machine such as a CI runner with passwordless sudo.
#
# It scores the service with systemd-analyze, installs the units unchanged,
# and drives list_inbox from the MCP client, through the hardened broker, over
# TLS to a local fake IMAP server. Then it does the same with a wrong password.
set -euo pipefail
repo=$(cd "$(dirname "$0")/../.." && pwd)
work=$(mktemp -d)
agent=$(id -un)
cd "$repo"

echo "== Exposure score"
systemd-analyze security --offline=true --threshold=15 examples/systemd/sendless-mcp@.service | tail -1

echo "== Install"
sudo python3 -m venv /opt/sendless-mcp
sudo /opt/sendless-mcp/bin/pip install --quiet "$repo"
sudo install -d -m 0755 /etc/sendless-mcp
printf '%s\n' '[mailboxes.ci]' 'address = "ci@example.com"' 'imap_host = "localhost"' 'imap_port = 9993' \
  > "$work/config.toml"
sudo install -m 0644 "$work/config.toml" /etc/sendless-mcp/config.toml
sudo install -d -m 0700 /etc/sendless-mcp/ci
password=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')
printf '%s\n' "$password" | sudo tee /etc/sendless-mcp/ci/imap-password > /dev/null
sudo chmod 0600 /etc/sendless-mcp/ci/imap-password
sudo install -m 0644 examples/systemd/sendless-mcp@.socket examples/systemd/sendless-mcp@.service /etc/systemd/system/
sudo groupadd --system sendless-mcp
sudo usermod -aG sendless-mcp "$agent"
sudo systemctl daemon-reload
sudo systemctl enable --now sendless-mcp@ci.socket

echo "== Fake IMAPS server with a CA trusted system-wide"
tests/systemd/make_certs.sh "$work/certs"
sudo cp "$work/certs/ca.crt" /usr/local/share/ca-certificates/sendless-mcp-ci.crt
sudo update-ca-certificates > /dev/null
python3 tests/systemd/fake_imaps.py "$work/certs/server.crt" "$work/certs/server.key" "$password" 9993 \
  > "$work/fake.log" 2>&1 &
fake=$!
trap 'kill $fake 2>/dev/null || true' EXIT
sleep 1

echo "== The agent's user cannot read the credential"
if cat /etc/sendless-mcp/ci/imap-password 2>/dev/null; then echo "credential readable"; exit 1; fi

echo "== list_inbox through the client and the hardened broker"
requests='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"list_inbox","arguments":{}}}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"send","arguments":{}}}'
# sg picks up the new group without a fresh login.
printf '%s\n' "$requests" | sg sendless-mcp -c "/opt/sendless-mcp/bin/sendless-mcp ci" > "$work/replies"
cat "$work/replies"
python3 - "$work/replies" <<'PY'
import json, sys
replies = {reply["id"]: reply for reply in map(json.loads, open(sys.argv[1]))}
listing = replies[2]["result"]
assert not listing["isError"], listing
messages = json.loads(listing["content"][0]["text"])["data"]
assert [(m["message"], m["subject"]) for m in messages] == [("ci:42:7", "Hello from CI")], messages
refused = replies[3]["result"]
assert refused["isError"] and "Unsupported mail operation" in refused["content"][0]["text"], refused
print("end-to-end OK")
PY

echo "== A refused login is named in the journal, without the server's reply or the password"
wrong=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')
printf '%s\n' "$wrong" | sudo tee /etc/sendless-mcp/ci/imap-password > /dev/null
sudo systemctl stop sendless-mcp@ci.service  # The next call starts it with the new password.
printf '%s\n' "$requests" | sg sendless-mcp -c "/opt/sendless-mcp/bin/sendless-mcp ci" > "$work/refused"
grep -q "Mail connection or operation failed" "$work/refused"
sudo journalctl --sync
sudo journalctl -u sendless-mcp@ci.service --no-pager > "$work/journal"
grep "sendless-mcp: ci: list_inbox failed: the server refused the login (LoginRefused)" "$work/journal"
if grep -qF -e AUTHENTICATIONFAILED -e "$wrong" -e "$password" "$work/journal" "$work/refused"; then
  echo "the journal or the reply holds server text or a password"; exit 1
fi

echo "== Broker state and journal"
systemctl show sendless-mcp@ci.service -p User -p ActiveState -p Result -p MemoryMax
sudo journalctl -u sendless-mcp@ci.service --no-pager | tail -20
if sudo journalctl -u sendless-mcp@ci.service --no-pager | grep -Ei "SIGSYS|core-dump|Traceback|Failed with result"; then
  echo "broker logged a failure"; exit 1
fi
cat "$work/fake.log"
