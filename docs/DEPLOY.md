# Server guide

This puts the service on a fresh Ubuntu server, with HTTPS and a view-only dashboard. Replace `203.0.113.10` with its address, and `example.com` with your domain.

## 1. Secure the server

Create your own user and copy your SSH key to it:

    ssh root@203.0.113.10
    adduser rudra && usermod -aG sudo rudra
    rsync --archive --chown=rudra:rudra ~/.ssh /home/rudra

If the server gave you a user such as `ubuntu` instead of `root`, use that user and skip this part.

**Open a second terminal and check that you can log in with your key.** Only then turn off passwords:

    echo -e "PasswordAuthentication no\nPermitRootLogin no" | sudo tee /etc/ssh/sshd_config.d/00-keys-only.conf
    sudo systemctl restart ssh

Allow only SSH and web traffic, and turn on automatic security updates:

    sudo ufw allow OpenSSH && sudo ufw allow 80,443/tcp && sudo ufw allow 443/udp && sudo ufw enable
    sudo apt update && sudo apt install -y unattended-upgrades

Docker ignores this firewall for the ports it publishes, so Compose publishes only Caddy to the world.

## 2. Install Docker

Follow https://docs.docker.com/engine/install/ubuntu/, then:

    sudo usermod -aG docker $USER

Log out and in again.

## 3. Point two names at the server

For example, `bulk.example.com` for the app and `status.example.com` for Grafana. A free DuckDNS name works too. Its subdomains lead to the same address, so `yourname.duckdns.org` and `status.yourname.duckdns.org` are enough.

## 4. Start it

    git clone <your repository> && cd hospital-bulk-processor
    cp .env.example .env

Edit `.env`. Run `openssl rand -hex 24` twice, once for each password:

    POSTGRES_PASSWORD=
    GRAFANA_PASSWORD=
    SITE_ADDRESS=bulk.example.com
    GRAFANA_ADDRESS=status.example.com
    COMPOSE_FILE=docker-compose.yml:compose.server.yml
    WEB_PROCESSES=4      # up to one per core
    WORKER_PROCESSES=4   # the same

Set the Postgres password before the first start. Postgres keeps the first one it is given. The `COMPOSE_FILE` line makes plain `docker compose` commands include the server file.

    docker compose up --build -d
    docker compose ps
    curl https://bulk.example.com/health

Caddy gets the HTTPS certificates by itself, usually within a minute.

## 5. Give reviewers a view-only login

In Grafana, go to **Administration > Users and access > Users**, and add a user with the **Viewer** role.

## 6. Hear about problems

- **Alerts:** set `ALERT_WEBHOOK_URL` in `.env` to any address that accepts a webhook, then run `docker compose up -d`.
- **The server itself:** alerts cannot be sent from a server that is down. Add `https://bulk.example.com/health` to a free outside checker, such as UptimeRobot.

## 7. Back up the database

Run `crontab -e` and add this line for a nightly backup, kept for 7 days:

    0 3 * * * cd ~/hospital-bulk-processor && mkdir -p ~/backups && docker compose exec -T postgres pg_dump -U hospital hospital > ~/backups/new.sql && gzip -c ~/backups/new.sql > ~/backups/$(date +\%u).sql.gz

## 8. Delete old batches, if you ever need to

Nothing runs this for you. Both commands look at finished batches older than 30 days. The first only counts them. The second deletes them from our database, but leaves the hospitals in the directory:

    docker compose exec api python -m app.cleanup --days 30
    docker compose exec api python -m app.cleanup --days 30 --delete

## Update it

    git pull && docker compose up --build -d
    docker compose restart loki alloy prometheus grafana   # they read their settings only at the start

Workers get 45 seconds to finish what they are doing. Anything still unfinished is picked up again afterwards.
