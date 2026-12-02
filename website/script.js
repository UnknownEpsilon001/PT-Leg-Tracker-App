// Videos and the app download are listed in media/media.json (see media/README.md).

// --- scroll reveal: sections rise in once, as they first come into view ---
document.documentElement.classList.add('js')
const seen = new IntersectionObserver(
  (entries) => {
    for (const e of entries) {
      if (e.isIntersecting) {
        e.target.classList.add('in')
        seen.unobserve(e.target)
      }
    }
  },
  { threshold: 0.12 },
)
for (const el of document.querySelectorAll('.reveal')) seen.observe(el)

// --- language: Thai by default, English for non-Thai browsers, remembered ---
const button = document.getElementById('lang')

function setLang(lang) {
  document.documentElement.lang = lang
  for (const el of document.querySelectorAll('[data-th]')) {
    el.textContent = el.dataset[lang]
  }
  for (const img of document.querySelectorAll('img[data-alt-en]')) {
    if (!img.dataset.altTh) img.dataset.altTh = img.alt
    img.alt = lang === 'en' ? img.dataset.altEn : img.dataset.altTh
  }
  for (const el of document.querySelectorAll('[data-label-en]')) {
    if (!el.dataset.labelTh) el.dataset.labelTh = el.getAttribute('aria-label')
    el.setAttribute('aria-label', lang === 'en' ? el.dataset.labelEn : el.dataset.labelTh)
  }
  button.textContent = lang === 'th' ? 'EN' : 'ไทย'
  localStorage.setItem('lang', lang)
}

const saved = localStorage.getItem('lang')
setLang(saved || (navigator.language.startsWith('th') ? 'th' : 'en'))
button.addEventListener('click', () => setLang(document.documentElement.lang === 'th' ? 'en' : 'th'))

// --- dark mode: theme.js already applied the saved or device choice ---
document.getElementById('theme').addEventListener('click', () => {
  const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark'
  document.documentElement.dataset.theme = next
  localStorage.setItem('theme', next)
})

const calm = matchMedia('(prefers-reduced-motion: reduce)').matches

// --- timeline: one real 34 s repetition at 4x. The playhead and the lit phase
//     read the same clock, so they cannot drift apart. ---
const CYCLE = [7, 10, 7, 10] // lift, hold, lower, rest (seconds)
const TOTAL = CYCLE.reduce((a, b) => a + b)
const SPEED = 4
const phases = [...document.querySelectorAll('.timeline .phase')]
const playhead = document.querySelector('.playhead')
if (playhead && !calm) {
  let lit = -1
  const tick = (now) => {
    const t = ((now / 1000) * SPEED) % TOTAL
    playhead.style.left = `calc(${(t / TOTAL) * 100}% - 1.5px)`
    let i = 0
    for (let edge = CYCLE[0]; t >= edge; edge += CYCLE[++i]);
    if (i !== lit) {
      phases[lit]?.classList.remove('now')
      phases[i].classList.add('now')
      lit = i
    }
    requestAnimationFrame(tick)
  }
  requestAnimationFrame(tick)
}

// --- photo viewer: any .zoom image opens large; Esc, the button or a click outside closes ---
const viewer = document.getElementById('viewer')
const viewerImg = document.createElement('img') // made here: an empty <img> in the markup reads as a broken image
viewer.insertBefore(viewerImg, viewer.querySelector('p'))
const viewerCaption = viewer.querySelector('p')
for (const img of document.querySelectorAll('img.zoom')) {
  img.addEventListener('click', () => {
    viewerImg.src = img.currentSrc || img.src
    viewerImg.alt = img.alt
    viewerCaption.textContent = img.alt
    viewer.showModal()
  })
}
document.getElementById('viewer-close').addEventListener('click', () => viewer.close())
viewer.addEventListener('click', (e) => {
  if (e.target === viewer) viewer.close()
})

// --- phone menu: opens the section list under the header, closes on a choice ---
const menu = document.getElementById('menu')
const sections = document.getElementById('sections')
function setMenu(open) {
  sections.classList.toggle('open', open)
  menu.setAttribute('aria-expanded', String(open))
}
menu.addEventListener('click', () => setMenu(!sections.classList.contains('open')))
sections.addEventListener('click', (e) => {
  if (e.target.closest('a')) setMenu(false)
})
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') setMenu(false)
})

// --- nav: underline the section being read ---
const links = new Map(
  [...document.querySelectorAll('.top nav a')].map((a) => [a.getAttribute('href').slice(1), a]),
)
const reading = new IntersectionObserver(
  (entries) => {
    for (const e of entries) {
      if (!e.isIntersecting) continue
      for (const a of links.values()) a.classList.remove('here')
      links.get(e.target.id)?.classList.add('here')
    }
  },
  { rootMargin: '-45% 0px -50% 0px' },
)
for (const id of links.keys()) {
  const section = document.getElementById(id)
  if (section) reading.observe(section)
}

fetch('media/media.json')
  .then((res) => (res.ok ? res.json() : {}))
  .then(showMedia)
  .catch(() => {}) // no media.json: the "coming soon" text stays

function showMedia(media) {
  const videos = Array.isArray(media.videos) ? media.videos : []
  if (videos.length) showVideos(videos)
  if (typeof media.apk === 'string' && media.apk) {
    const path = `media/${media.apk}`
    fetch(path, { method: 'HEAD' })
      .then((res) => {
        // Static hosts can serve index.html for an APK that was never uploaded.
        if (res.ok && !res.headers.get('content-type')?.includes('text/html')) showApk(path)
      })
      .catch(() => {}) // Keep the download disabled when the asset is unavailable.
  }
}

function showVideos(videos) {
  const list = document.getElementById('video-list')
  list.replaceChildren(
    ...videos.map((id) => {
      const frame = document.createElement('iframe')
      frame.src = `https://www.youtube-nocookie.com/embed/${encodeURIComponent(id)}`
      frame.title = 'Med-Flex Auto Smart video'
      frame.loading = 'lazy'
      frame.allow = 'encrypted-media; picture-in-picture'
      frame.allowFullscreen = true
      return frame
    }),
  )
}

function showApk(url) {
  const link = document.getElementById('apk-link')
  link.href = url
  link.setAttribute('download', '')
  link.classList.remove('disabled')
  link.removeAttribute('aria-disabled')
  link.dataset.th = 'ดาวน์โหลดแอป (.apk)'
  link.dataset.en = 'Download the app (.apk)'
  link.textContent = link.dataset[document.documentElement.lang]
}
