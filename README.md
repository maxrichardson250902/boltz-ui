# boltz-ui

Web frontend for submitting Boltz structure prediction jobs to a GPU machine.
Runs on your always-on server, wakes the 3090 via Wake-on-LAN, runs Boltz remotely, returns results to CopyParty.

## Stack

| Component | Details |
|---|---|
| Frontend | Vanilla HTML/CSS/JS — industrial grey aesthetic |
| Backend | Python FastAPI + SQLite job queue |
| Compute | Remote 3090 PC via SSH + Wake-on-LAN |
| Results | Synced back via rsync into CopyParty folder |

## Supported input types

- Protein only (single chain or multimer via comma-separated IDs)
- Protein + Ligand (SMILES or CCD code)
- Multimer (multiple protein chains)
- Affinity prediction (protein–ligand binding)
- Custom (any combination — octamers, multiple ligand types etc.)

## Prerequisites

### On the server (where this runs)
```bash
sudo apt install wakeonlan openssh-client rsync
```

### SSH key setup (passwordless access to 3090)
```bash
ssh-keygen -t ed25519 -f ~/.ssh/boltz_key -N ""
ssh-copy-id -i ~/.ssh/boltz_key your_username@192.168.1.XXX
```

Test it:
```bash
ssh -i ~/.ssh/boltz_key your_username@192.168.1.XXX echo "ok"
```

### On the 3090
```bash
mkdir -p ~/boltz-jobs
# Boltz must be installed and on PATH for non-interactive SSH sessions
# Add to ~/.bashrc on the 3090:
# export PATH="$PATH:/path/to/boltz/bin"
# or if using conda:
# conda activate boltz
```

## Install

```bash
git clone https://github.com/yourname/boltz-ui ~/services/boltz-ui
cd ~/services/boltz-ui
cp .env.example .env
nano .env # fill in PC_MAC, PC_IP, PC_USER etc.
docker compose up -d
```

Open http://localhost:3001

## Update

```bash
git pull
docker compose up -d --build
```

## How it works

1. Submit a job via the web UI
2. Backend saves job to SQLite, returns immediately
3. Background task wakes the 3090 via WoL magic packet
4. Polls SSH port until 3090 is online
5. Copies input YAML to 3090, runs `boltz predict`
6. rsync results back to the server
7. Results appear in CopyParty; UI shows live log and status

## Job structure

Results land in `./jobs/results/<job_id>/` on the server.
Point `COPYPARTY_RESULTS_URL` at wherever CopyParty serves this folder.
