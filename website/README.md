# Med-Flex Auto Smart website

A public, static page for judges and the public, in Thai and English. It never
talks to the therapy server, which stays private behind its token.

## Videos and the app download

`media/media.json` lists the YouTube ids and where the `.apk` is. It points at
the newest GitHub release, so a new version tag updates the download with no
change here; `media/README.md` says how to use a local file instead. Videos
play through youtube-nocookie.com.

## Preview

Open `index.html` in a browser, or serve the folder:

```powershell
cd website; python -m http.server 8080
```

## Deploy on Cloudflare Pages

The `.apk` is gitignored, so deploy by uploading the folder rather than from
Git:

1. Cloudflare dashboard, then Workers & Pages, then Create, then Pages, then
   "Upload assets".
2. Upload this `website` folder, `media/med-flex.apk` included.
3. Optional: add your domain under Custom domains.

To upload again after a change, from the repo root:

```powershell
npx wrangler pages deploy website --project-name med-flex
```

`_headers` sets the security headers Cloudflare Pages serves: a strict
Content-Security-Policy that allows only this site, Google Fonts and YouTube
embeds.

## Photos

`img/` holds web-sized copies (1400 px, about 200 KB each) of photos in
`docs/Device/`. Re-encoding dropped the camera metadata. The site shows only
the machine, no patients, and names only the college, the lead teacher and the
physical therapist.
