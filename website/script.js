// Fill these in when the media exists; nothing else needs editing.
// videos: YouTube video ids, e.g. "dQw4w9WgXcQ" from youtube.com/watch?v=dQw4w9WgXcQ
// apkUrl: where the .apk is hosted, e.g. a GitHub Releases download link
const CONFIG = {
  videos: [],
  apkUrl: '',
}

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

// --- videos ---
if (CONFIG.videos.length) {
  const list = document.getElementById('video-list')
  list.replaceChildren(
    ...CONFIG.videos.map((id) => {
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

// --- app download ---
if (CONFIG.apkUrl) {
  const link = document.getElementById('apk-link')
  link.href = CONFIG.apkUrl
  link.classList.remove('disabled')
  link.removeAttribute('aria-disabled')
  link.dataset.th = 'ดาวน์โหลดแอป (.apk)'
  link.dataset.en = 'Download the app (.apk)'
  link.textContent = link.dataset[document.documentElement.lang]
}
