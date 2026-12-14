# Ease Upload Gateway: setup (about 10 minutes, free)

Photo and video uploads go through this small Cloudflare Worker instead of through Render, so Render's free
plan (5 GB of outgoing traffic a month) is only used for small requests: sign-in, gallery lists, PINs,
notifications. Cloudflare does not charge for traffic, and the free Workers plan allows 100,000 requests a day.

Until both halves are set up, nothing changes: uploads keep going through Render as before. If the gateway
is ever unreachable from a phone's network, that phone's uploads automatically go through Render instead.

## 1. Make the shared secret

Run this in PowerShell. It puts a long random text on your clipboard; paste it into a Notepad window for the
next steps, and close Notepad without saving once you're done:

```powershell
$b = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b); Set-Clipboard (([Convert]::ToBase64String($b)) -replace '[+/=]', '')
```

## 2. Create the Worker on Cloudflare

1. Go to https://dash.cloudflare.com and sign up (free). No card is needed for Workers Free.
2. Open **Workers & Pages** -> **Create** -> **Create Worker** (the "Hello World" starter).
   Name it `ease-upload`, then **Deploy**.
3. Click **Edit code**, delete everything in `worker.js`, paste the whole of
   `upload_gateway/worker.js` from this folder, then **Deploy**.
4. Go back to the Worker -> **Settings** -> **Variables and Secrets** -> **Add**:
   - Type **Secret**, name `BUNNY_STORAGE_PASSWORD`, value: your Bunny storage zone password
     (the same one Render has).
   - Type **Secret**, name `GATEWAY_SECRET`, value: the random text from step 1.
   Then **Deploy**.
5. Copy the Worker's address shown on its page, like `https://ease-upload.YOURNAME.workers.dev`.
   Open it in a browser: it should show `"ready":true`.

## 3. Tell Render about it

Render dashboard -> **smart-ease-photobook-designer** -> **Environment** -> add:

- `UPLOAD_GATEWAY_URL` = the Worker address from step 2.5 (no slash at the end)
- `UPLOAD_GATEWAY_SECRET` = the same random text from step 1

**Save Changes** (Render restarts the server by itself).

## How it works

1. The app asks Render for a **ticket**: a small signed note saying where one file may be saved and how
   large it may be (only for the photographer's own gallery, within their plan's storage).
2. The app sends the file to the gateway with that ticket. The gateway checks the signature, saves the
   file in Bunny Storage, and answers with a signed **receipt**.
3. The app gives the receipt to Render, which checks it and adds the file to the gallery.

Videos and other large files go up in pieces the same way (at most 45 pieces, 8 to 92 MB each), and the
gateway joins the pieces at the end. The Bunny password stays inside the gateway and is never sent to phones.
