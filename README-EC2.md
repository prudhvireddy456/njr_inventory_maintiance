# NJR General Store - EC2 deployment

This bundle runs the Flask app in Docker on one Linux VM and connects it to Cloudflare using an outbound Tunnel. It is not the Android/Termux bundle. The app uses SQLite, so run one app instance and keep its persistent Docker volume.

## 1. Prepare the GitHub repository

Extract the ZIP on your computer and push the **contents** to a private GitHub repository, keeping `retail_templates/` and `retail_static/` as directories beside `app.py`. Do not upload only the ZIP if you plan to deploy with `git clone`.

The app expects the template and static directories in those locations. The ZIP does not contain your database, product data, `.env`, or Cloudflare token.

## 2. Prepare the Linux server

Create an Ubuntu EC2 or Lightsail instance, install Docker Engine and the Docker Compose plugin, and clone your private repository. In the AWS security group, allow SSH only from your administrator IP. Cloudflare Tunnel connects outbound, so do not open ports 8000, 80, or 443 to the internet.

From the cloned project directory, create the private environment file:

```sh
cp .env.example .env
chmod 600 .env
python3 -c "import secrets; print(secrets.token_hex(32))"
```

Edit `.env` and replace `STORE_SECRET_KEY` with the generated value. Set `CLOUDFLARE_TUNNEL_TOKEN` to the token for your Cloudflare Tunnel. Do not commit `.env` or share its contents.

## 3. Initialize and start the app

```sh
docker compose build
docker compose run --rm app python -m flask --app app init-db
docker compose run --rm app python -m flask --app app create-admin
```

Create the Cloudflare Tunnel in the Cloudflare dashboard and configure its public hostname route to the origin service `http://app:8000`. Add a Cloudflare Access policy for the staff who should use the store, then start both containers:

```sh
docker compose -f compose.yaml -f compose.cloudflare.yaml up -d
docker compose ps
docker compose logs --tail=100 app cloudflared
```

The `app` hostname is reachable by `cloudflared` on the Compose network. Do not change the Tunnel origin to `localhost:8000`; that would point to the Tunnel container itself. The app's host-side port is bound to `127.0.0.1` for local checks only.

## 4. Updates and data safety

Update the code without deleting the database volume:

```sh
git pull
docker compose build
docker compose -f compose.yaml -f compose.cloudflare.yaml up -d
```

The SQLite database is in the named volume `njr_store_data`. Back it up regularly to encrypted storage outside the VM and test restoring a backup. Never run multiple app replicas against this SQLite database. Protect `.env` and the Cloudflare token as credentials; rotate them if exposed.

## GitHub upload from Windows

If using a new private repository, extract the ZIP, open PowerShell in the extracted folder, and run:

```powershell
git init
git add .
git status
git commit -m "Add NJR store EC2 deployment"
git branch -M main
git remote add origin https://github.com/YOUR-ACCOUNT/YOUR-PRIVATE-REPO.git
git push -u origin main
```

Review `git status` before committing. The `.gitignore` excludes local databases, product data, and `.env` credentials.
