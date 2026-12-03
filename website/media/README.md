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

`apk` points at `releases/latest/download/med-flex.apk` on GitHub, which the
release workflow fills on every `vX.Y.Z` tag, so a new release needs no change
here. To serve a local file instead, set `apk` to a bare file name such as
`med-flex.apk` and copy the file into this folder. To build it from the app:

```powershell
.\website\build-apk.ps1
```

Cloudflare Pages serves files up to 25 MB, so keep the `.apk` under that.
`.apk` files are gitignored, so upload the `website` folder directly (see
`../README.md`) instead of deploying from Git.
