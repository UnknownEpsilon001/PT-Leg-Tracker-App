# Videos and the app download

Everything the website shows from this folder is listed in `media.json`.

## Add a video

Put the YouTube id in `videos`. The id is the part after `v=` in a link like
`youtube.com/watch?v=8epqsyAOZgE`, or after `youtu.be/`. Videos appear in the
order listed.

```json
{ "videos": ["8epqsyAOZgE", "anotherId123"], "apk": "med-flex.apk" }
```

## Replace the app

Copy the new `.apk` into this folder as `med-flex.apk`, or use another name
and change `apk` to match. To build it from the app:

```powershell
.\website\build-apk.ps1
```

Cloudflare Pages serves files up to 25 MB, so keep the `.apk` under that.
`.apk` files are gitignored, so upload the `website` folder directly (see
`../README.md`) instead of deploying from Git.
