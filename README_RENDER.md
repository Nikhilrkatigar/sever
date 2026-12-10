# Bank Audit License Server on Render + MongoDB

## MongoDB Atlas

1. Create a free MongoDB Atlas cluster.
2. Create a database user and password.
3. Allow network access from Render. For easiest setup, add `0.0.0.0/0`.
4. Copy the SRV connection string, for example:

```text
mongodb+srv://USER:PASSWORD@cluster0.xxxxx.mongodb.net/?retryWrites=true&w=majority
```

## Render

1. Push this project to GitHub.
2. In Render, create a new **Web Service**.
3. Set the root directory to `server`.
4. Use:

```text
Build Command: pip install -r requirements.txt
Start Command: gunicorn --bind 0.0.0.0:$PORT app:app
```

5. Add environment variables:

```text
ADMIN_KEY=use-a-long-random-secret
MONGODB_URI=mongodb+srv://...
MONGODB_DB=bank_audit_licensing
```

6. Deploy. Your validation URL will be:

```text
https://sever-l6o8.onrender.com/validate
```

Health check URLs:

```text
https://sever-l6o8.onrender.com/
https://sever-l6o8.onrender.com/health
```

If `/health` says `database_unavailable`, check that `MONGODB_URI` is set on the new Render service. Suspended or recreated services do not always keep the old environment variables. Keep the real MongoDB URI only in Render environment variables, not in this file.

The desktop app requires one real server validation per license per day. If the server cannot be reached after login, the app keeps trying during a 5-minute window and logs out if the daily server check is still not complete.

## Desktop App

The server address is `_SERVER_URL` in `license_engine.py` (or the `BANK_AUDIT_SERVER_URL`
environment variable). The admin key is **never** put in the code: it would ship inside every
client app. On the admin PC only, set it once in PowerShell, then reopen admin.exe:

```powershell
[Environment]::SetEnvironmentVariable('BANK_AUDIT_ADMIN_KEY', '<same value as ADMIN_KEY>', 'User')
```

## Endpoints

Client:

```text
POST /validate
```

Admin:

```text
POST /admin/register
POST /admin/extend
POST /admin/revoke
POST /admin/restore
GET  /admin/list
```

Admin endpoints require:

```text
X-Admin-Key: your ADMIN_KEY
```
