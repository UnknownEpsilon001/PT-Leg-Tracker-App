# Med-Flex Auto Smart website

A public, static page for judges and the public, in Thai and English. It never
talks to the therapy server, which stays private behind its token.

## Add the videos and the app

Edit `CONFIG` at the top of `script.js`:

- `videos`: YouTube video ids, for example `["dQw4w9WgXcQ"]`. They play through
  youtube-nocookie.com.
- `apkUrl`: the .apk download link, for example a GitHub Releases asset. Until
  it is set, the download button reads "เร็วๆ นี้" (Coming soon) and does nothing.

## Preview

Open `index.html` in a browser, or serve the folder:

```powershell
cd website; python -m http.server 8080
```

## Deploy on Cloudflare Pages

1. Cloudflare dashboard → Workers & Pages → Create → Pages.
2. Connect the GitHub repo, or use "Upload assets" and pick this folder.
3. Build command: none. Build output directory: `website`.
4. Optional: add your domain under Custom domains.

`_headers` sets the security headers Cloudflare Pages serves: a strict
Content-Security-Policy that allows only this site, Google Fonts and YouTube
embeds.

## Photos

`img/` holds web-sized copies (1400 px, about 200 KB each) of photos in
`docs/Device/`. Re-encoding dropped the camera metadata. The site shows only
the machine, no patients, and names only the college, the lead teacher and the
physical therapist.
