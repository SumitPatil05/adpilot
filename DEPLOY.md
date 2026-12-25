# Hosting the AdPilot demo

This puts the demo on a small server in AWS Mumbai at an `https://` link, behind a
password, running 24x7. It uses the mock Amazon Ads API and synthetic data only: no
Amazon or Anthropic credentials go on the server.

What runs (all in `deploy/docker-compose.yml`):

- **app**: the mock Amazon Ads API, AdPilot and the dashboard in one container. On
  start it builds six simulated days (about 12 minutes), then keeps going at one
  simulated hour per real hour, so the alerts, team chat and Impact tab keep moving.
- **db**: Postgres, reachable only inside the server.
- **caddy**: HTTPS with a free, automatically renewed Let's Encrypt certificate.

Restarting the app container rebuilds the demo, so the story starts fresh each time.

## 1. Create the server (about 10 minutes)

1. In the AWS console open **Lightsail** and choose **Create instance**.
2. Region: **Mumbai (ap-south-1)**. Platform: **Linux/Unix**. Blueprint: **OS Only ->
   Ubuntu 24.04 LTS**.
3. Size: **4 GB RAM, 2 vCPUs** (2 GB works but the first build is slower and tight on
   memory). Check the current price on the [Lightsail pricing page](https://aws.amazon.com/lightsail/pricing).
4. Create it, then under **Networking**: attach a **static IP**, and in the IPv4
   firewall add **HTTPS (443)**. HTTP (80) and SSH (22) are open by default; keep 80
   open because Let's Encrypt uses it.

## 2. Point a web address at it

- With a domain: add a DNS **A record**, for example `demo.yourdomain.com`, pointing
  to the static IP.
- Without one: use `<ip-with-dashes>.sslip.io`, for example `13-233-10-20.sslip.io`.
  It needs no setup and still gets a real certificate.

## 3. Install and start (about 15 minutes)

Connect with **Connect using SSH** in Lightsail, then:

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker ubuntu && newgrp docker
git clone https://github.com/SumitPatil05/adpilot.git   # private: sign in or use a deploy key
cd adpilot/deploy
cp demo.env.example demo.env
nano demo.env        # set DOMAIN and a long ADPILOT_DASHBOARD_PASSWORD
docker compose up -d --build
docker compose logs -f app   # wait for "Dashboard on port 8501", then Ctrl+C
```

Open `https://<DOMAIN>` and enter the password.

## Everyday use

| To | Run in `adpilot/deploy` |
|---|---|
| Reset the demo story before a meeting | `docker compose restart app` (ready again in ~12 min) |
| Update to the latest code | `git pull && docker compose up -d --build` |
| See what AdPilot is doing | `docker compose logs -f app` |
| Stop everything | `docker compose down` |

To make a simulated day pass faster, set `ADPILOT_DEMO_PACE=300` (a day every 2 hours)
in `demo.env` and run `docker compose up -d`.

## Notes

- The shared password is checked by the dashboard over HTTPS, fine for prospects. For
  per-person sign-in, set `ADPILOT_ADMIN_EMAIL` and `ADPILOT_ADMIN_PASSWORD` in `demo.env`,
  sign in as that admin and add people on the Users page: agency admins, analysts, and
  brand viewers who see only their own brand, read-only.
- The server holds no secrets beyond that password. When real Amazon access comes, the
  live connection runs in its own setup (`python -m adpilot.connect`), not this demo.
- A Lightsail snapshot is not needed: everything rebuilds from the repository.
