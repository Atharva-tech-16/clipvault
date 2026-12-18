# ClipVault — HD & 4K Video Downloader Web App

A Google OAuth–protected, SEO-ready web app for downloading YouTube videos in up to 4K Ultra HD (`2160p`, `1440p`, `1080p`, `720p`, `480p`, `360p`) or `320kbps` MP3.

## 1. Set up Google OAuth 2.0
1. Open [Google Cloud Console → Credentials](https://console.cloud.google.com/apis/credentials).
2. Create an **OAuth client ID** (Application type: **Web application**).
3. Add **Authorized redirect URIs**:
   - Local: `http://localhost:8080/auth/callback`
   - Production: `https://YOUR_CLOUD_RUN_URL/auth/callback`
4. Copy the Client ID and Client Secret into `.env` (see `.env.example`).

## 2. Run Locally
```powershell
$env:GOOGLE_CLIENT_ID="your-client-id"
$env:GOOGLE_CLIENT_SECRET="your-client-secret"
$env:SESSION_SECRET="any-long-random-string"
$env:BASE_URL="http://localhost:8080"
& "$env:LOCALAPPDATA\Programs\Python\Python314\python.exe" -m uvicorn server:app --host 127.0.0.1 --port 8080
```

## 3. Deploy to Google Cloud Run
```powershell
gcloud run deploy clipvault `
  --source . `
  --region us-central1 `
  --allow-unauthenticated `
  --memory 2Gi `
  --cpu 2 `
  --timeout 900 `
  --set-env-vars "GOOGLE_CLIENT_ID=...,GOOGLE_CLIENT_SECRET=...,SESSION_SECRET=...,BASE_URL=https://..."
```
