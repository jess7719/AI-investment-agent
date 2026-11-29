"""Run an approved repair through temporary IP-restricted SSH; always restore the firewall."""

import argparse
import getpass
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import urllib.request
import sys


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", required=True, choices=["fieldnote-web", "fieldnote-web-v2"])
    parser.add_argument("--command-file", required=True, type=Path)
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    state = root / ".cache" / "aws-setup"
    env = os.environ.copy()
    env.update(AWS_CONFIG_FILE=str(state / "config"),
               AWS_SHARED_CREDENTIALS_FILE=str(state / "credentials"),
               AWS_LOGIN_CACHE_DIRECTORY=str(state / "login-cache"), AWS_PAGER="")
    cli = state / "cli" / "Amazon" / "AWSCLIV2" / "aws.exe"

    def aws(*arguments):
        result = subprocess.run([str(cli), *arguments, "--profile", "fieldnote", "--output", "json"],
                                env=env, check=True, capture_output=True, text=True)
        return json.loads(result.stdout) if result.stdout.strip() else None

    access = aws("lightsail", "get-instance-access-details", "--instance-name", args.instance,
                 "--protocol", "ssh")["accessDetails"]
    key = state / (args.instance + "-key.pem")
    certificate = Path(str(key) + "-cert.pub")
    key.write_bytes((access["privateKey"].strip() + "\n").encode())
    if os.name == "nt":
        subprocess.run(["icacls", str(key), "/inheritance:r", "/grant:r", getpass.getuser() + ":(F)"],
                       check=True, stdout=subprocess.DEVNULL)
    else:
        key.chmod(0o600)
    if access.get("certKey"):
        certificate.write_bytes((access["certKey"].strip() + "\n").encode())
    states = aws("lightsail", "get-instance-port-states", "--instance-name", args.instance)["portStates"]
    existing = [{k: value for k, value in port.items()
                 if k in {"fromPort", "toPort", "protocol", "cidrs", "ipv6Cidrs", "cidrListAliases"}}
                for port in states if port["state"] == "open"]
    if any(p["fromPort"] <= 22 <= p["toPort"] for p in existing):
        raise RuntimeError("SSH is already open; review the existing firewall before proceeding")
    with urllib.request.urlopen("https://checkip.amazonaws.com", timeout=10) as response:
        source = ipaddress.ip_address(response.read().decode().strip())
    restore = {"instanceName": args.instance, "portInfos": existing}
    opened = {"instanceName": args.instance, "portInfos": existing + [{
        "fromPort": 22, "toPort": 22, "protocol": "tcp", "cidrs": [str(source) + "/32"]}]}
    request_file = state / "temporary-ssh-firewall.json"

    def firewall(request):
        request_file.write_text(json.dumps(request))
        aws("lightsail", "put-instance-public-ports", "--cli-input-json", "file://" + str(request_file))

    try:
        firewall(opened)
        command = ["ssh", "-i", str(key), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                   "-o", "StrictHostKeyChecking=accept-new", "-o", "HostKeyAlias=" + args.instance,
                   "-o", 'UserKnownHostsFile="' + str(state / "known-hosts") + '"',
                   "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=20"]
        command += [access["username"] + "@" + access["ipAddress"], "sudo bash -s"]
        # Text-mode stdin on Windows converts LF into CRLF, which breaks Bash.
        result = subprocess.run(command, input=args.command_file.read_text(encoding="utf-8-sig").encode(),
                                capture_output=True, timeout=args.timeout)
        output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
        activation_file = state / "ssm-activation.json"
        if activation_file.exists():
            activation = json.loads(activation_file.read_text(encoding="utf-8-sig"))
            output = output.replace(activation["ActivationCode"], "[registration code redacted]")
        print(output)
        if result.returncode:
            raise RuntimeError(f"Remote command exited with status {result.returncode}")
    finally:
        firewall(restore)
        print("Temporary SSH rule removed; original web-only firewall restored.")


if __name__ == "__main__":
    main()
