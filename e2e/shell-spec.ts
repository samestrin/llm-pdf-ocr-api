// The demo shell as a measured list: the pass rule for AC5 of the "match the demo
// shell" epics (owner, 2026-12-01). PDF Chat, PDF OCR and Translate each copy this
// file unchanged into their own e2e folder and check their page against it with
// `shellDifferences`; a difference fails the test. It imports only Playwright's types,
// so it is the same file in all three repos. Change it in all three at once, or not at all.
//
// Sources, written on each row:
//   spec      fleet-deploy docs/demo-shell.md (the shell spec, owner decision 36A).
//   owner     the owner's direction on EST-10068 (2026-12-01): the header is 56 px with
//             its border, content 1216 px at 1600 and 2000, the nav beside the name.
//   measured  where the spec is silent: what PDF Chat (llm-pdf-chatbot 112c884) and
//             PDF OCR (llm-pdf-ocr-api 0d4a7ec) both render from `main`, measured in
//             Chromium on 2026-12-01 at the four widths in both themes. Geometry was
//             the same in light and dark. Where the two differ the row says which
//             one it follows and why.
//
// The page is loaded at each width with no stored theme choice and the colour scheme
// emulated, scrolled to the top, on a public demo (so the key panel and its notice show).

import type { Page } from '@playwright/test'

export const SHELL_WIDTHS = [375, 1280, 1600, 2000] as const
export const SHELL_THEMES = ['light', 'dark'] as const
export const SHELL_HEIGHT = 900

export type ShellWidth = (typeof SHELL_WIDTHS)[number]
export type ShellTheme = (typeof SHELL_THEMES)[number]

/** A value for every width and theme, per width, or per theme. */
type Expected<T> = T | Partial<Record<ShellWidth, T>> | Partial<Record<ShellTheme, T>>

export interface ShellRow {
  item: string
  /** A Playwright selector; the first match is measured unless `all` is set. */
  selector: string
  /**
   * Box (px, from the viewport's top left): x, y, width, height, right, bottom,
   * centerX, centerY, baseline (of its first line of text). Also: visible (boolean),
   * lines (line boxes of its text),
   * text (the trimmed text, a RegExp to match), count (matches of `count` inside
   * it), or `css:<property>` (the computed value, a string).
   */
  property: string
  expected: Expected<number | string | boolean | RegExp>
  /** Measure the property minus this edge of another element (a gap, in px). */
  from?: { selector: string; edge: 'x' | 'y' | 'right' | 'bottom' | 'baseline' }
  /** For property `count`: what to count inside the element. */
  count?: string
  /** Check every match, not only the first. */
  all?: boolean
  source: string
}

// Shared tokens (spec, Tokens), as Chromium reports them.
const TEXT = { light: 'rgb(21, 23, 28)', dark: 'rgb(230, 232, 236)' }
const MUTED = { light: 'rgb(84, 90, 101)', dark: 'rgb(161, 167, 179)' }
const SURFACE = { light: 'rgb(255, 255, 255)', dark: 'rgb(23, 26, 32)' }
const BORDER = { light: 'rgb(220, 223, 229)', dark: 'rgb(44, 49, 58)' }
const BG = { light: 'rgb(244, 245, 247)', dark: 'rgb(15, 17, 21)' }
const NONE = 'rgba(0, 0, 0, 0)'

// The 1216 px box (76rem), centred, at each width; at 375 px it is the window less
// the 16 px gutters (main) or the whole window (the bar's and the footer's rows,
// which keep the gutter inside as padding).
const BOX_X = { 375: 16, 1280: 32, 1600: 192, 2000: 392 }
const BOX_W = { 375: 343, 1280: 1216, 1600: 1216, 2000: 1216 }
const ROW_X = { 375: 0, 1280: 32, 1600: 192, 2000: 392 }
const ROW_W = { 375: 375, 1280: 1216, 1600: 1216, 2000: 1216 }
// Text inside the bar and the footer row starts 16 px into the row (its padding).
const INSET_X = { 375: 16, 1280: 48, 1600: 208, 2000: 408 }
// ... and ends 16 px before the row's right edge.
const INSET_RIGHT = { 375: 359, 1280: 1232, 1600: 1392, 2000: 1592 }
const DESKTOP = <T>(value: T) => ({ 1280: value, 1600: value, 2000: value })

const HEADER = 'header'
const ROW = 'header > :first-child'
const NAME = 'header a[href="/"]'
const NAV = 'header nav[aria-label="Main"]'
// The bar's own nav is the first; the phone menu (a second nav named Main) is not measured here.
const NAV_LINKS = `${NAV} >> nth=0 >> a`
const TOGGLE = 'header button:has-text("theme")'
const MENU = 'header button[aria-expanded]'
const CONTENT = 'main > :first-child'
const TITLE = 'main h1'
const TAGLINE = 'main h1 + p'
const PANEL = 'section[aria-label="Model access"]'
const NOTICE = 'section[aria-label="Model access"] > :first-child'
const FOOTER = 'footer'
const FOOTER_ROW = 'footer > :first-child'
const COPY = 'footer p'
const FOOTER_NAV = 'footer nav[aria-label="Footer"]'

export const SHELL: ShellRow[] = [
  { item: 'no sideways scroll', selector: 'html', property: 'overflowX', expected: 0, source: 'spec: Page frame' },
  { item: 'page background', selector: 'body', property: 'css:background-color', expected: BG, source: 'spec: Page frame, --color-bg' },

  // Header bar
  { item: 'header height, border included', selector: HEADER, property: 'height', expected: 56, source: 'owner: 56 px with the border; spec: Header bar' },
  { item: 'header at the top', selector: HEADER, property: 'y', expected: 0, source: 'spec: sticky, top 0' },
  { item: 'header full width', selector: HEADER, property: 'width', expected: { 375: 375, 1280: 1280, 1600: 1600, 2000: 2000 }, source: 'spec: full-width bar' },
  { item: 'header sticky', selector: HEADER, property: 'css:position', expected: 'sticky', source: 'spec: Header bar' },
  { item: 'header bottom border', selector: HEADER, property: 'css:border-bottom-width', expected: '1px', source: 'spec: Header bar' },
  { item: 'header border colour', selector: HEADER, property: 'css:border-bottom-color', expected: BORDER, source: 'spec: --color-border' },
  { item: 'header background', selector: HEADER, property: 'css:background-color', expected: SURFACE, source: 'spec: --color-surface' },
  { item: 'header row left edge', selector: ROW, property: 'x', expected: ROW_X, source: 'spec: 76rem centred row, padding inside' },
  { item: 'header row width', selector: ROW, property: 'width', expected: ROW_W, source: 'spec: Acceptance, the inner row is 1216 px at 1600' },

  // Logo and name. PDF OCR starts its name 16 px further out (its row is 1248 px):
  // the spec puts the 16 px padding inside the 1216 px row, as PDF Chat and Translate do.
  { item: 'name left edge', selector: NAME, property: 'x', expected: INSET_X, source: 'spec: row padding 0 1rem inside 76rem; operator check EST-10052' },
  { item: 'name on one line', selector: NAME, property: 'height', expected: 33, source: 'spec: 1.5em logo at --text-xl, nowrap (measured: both 33)' },
  { item: 'name size', selector: NAME, property: 'css:font-size', expected: '22px', source: 'spec: --text-xl' },
  { item: 'name weight', selector: NAME, property: 'css:font-weight', expected: '650', source: 'spec: --weight-bold' },
  { item: 'name does not wrap', selector: NAME, property: 'css:white-space', expected: 'nowrap', source: 'spec: Header bar' },
  { item: 'name colour', selector: NAME, property: 'css:color', expected: TEXT, source: 'spec: --color-text' },

  // Nav slot: beside the name, text links, hidden below 48rem.
  { item: 'nav shown from 48rem', selector: NAV, property: 'visible', expected: { 375: false, ...DESKTOP(true) }, source: 'spec: shown from 48rem up' },
  { item: 'nav beside the name', selector: NAV, property: 'x', from: { selector: NAME, edge: 'right' }, expected: DESKTOP(16), source: 'owner: beside the name; measured: both 16 (bar gap --space-4)' },
  { item: 'nav centred in the bar', selector: NAV, property: 'centerY', expected: DESKTOP(27.5), source: 'measured: both 27.5 (align-items: center in the 55 px row)' },
  { item: 'nav text only', selector: NAV, property: 'count', count: 'svg, img', expected: 0, source: 'owner: text only' },
  { item: 'nav link height', selector: NAV_LINKS, all: true, property: 'height', expected: DESKTOP(40), source: 'measured: both 40 (padding --space-2 --space-3)' },
  { item: 'nav link size', selector: NAV_LINKS, all: true, property: 'css:font-size', expected: DESKTOP('16px'), source: 'measured: both 16px (--text-base)' },
  // PDF Chat drew 400, PDF OCR and Translate 500: the spec's controls are --weight-medium.
  { item: 'nav link weight', selector: NAV_LINKS, all: true, property: 'css:font-weight', expected: DESKTOP('500'), source: 'measured: PDF OCR and Translate 500; spec: --weight-medium' },
  { item: 'nav link underline', selector: NAV_LINKS, all: true, property: 'css:text-decoration-line', expected: DESKTOP('none'), source: 'measured: both none' },

  // Theme toggle and menu button, the right group.
  { item: 'theme button height', selector: TOGGLE, property: 'height', expected: 42, source: 'spec: Theme toggle, 42 px' },
  { item: 'theme button text', selector: TOGGLE, property: 'css:font-size', expected: '16px', source: 'spec: Theme toggle, 16 px' },
  { item: 'theme button one line', selector: TOGGLE, property: 'css:white-space', expected: 'nowrap', source: 'spec: Theme toggle' },
  { item: 'theme button at the right', selector: TOGGLE, property: 'right', expected: { ...INSET_RIGHT, 375: 309 }, source: 'spec: right group; at 375 the 42 px menu button and an 8 px gap follow it' },
  { item: 'theme button centred', selector: TOGGLE, property: 'centerY', expected: 27.5, source: 'measured: both 27.5' },
  { item: 'menu button below 48rem', selector: MENU, property: 'visible', expected: { 375: true, ...DESKTOP(false) }, source: 'spec: menu button below 48rem' },
  { item: 'menu button size', selector: MENU, property: 'width', expected: { 375: 42 }, source: 'measured: both 42' },
  { item: 'menu button height', selector: MENU, property: 'height', expected: { 375: 42 }, source: 'measured: both 42' },
  { item: 'menu button at the right', selector: MENU, property: 'right', expected: { 375: INSET_RIGHT[375] }, source: 'spec: row padding 1rem' },

  // Content
  { item: 'content left edge', selector: CONTENT, property: 'x', expected: BOX_X, source: 'spec: 76rem centred, main padding outside' },
  { item: 'content width', selector: CONTENT, property: 'width', expected: BOX_W, source: 'owner: 1216 px at 1600 and 2000; spec: Acceptance' },

  // Title row: the h1, then the tagline beside it from 48rem, under it below.
  { item: 'title left edge', selector: TITLE, property: 'x', expected: BOX_X, source: 'spec: first thing in main' },
  { item: 'title top', selector: TITLE, property: 'y', expected: 72, source: 'spec: main padding 1rem under the 56 px bar' },
  { item: 'title height', selector: TITLE, property: 'height', expected: 27.5, source: 'measured: both 27.5 (--text-xl at --leading-tight)' },
  { item: 'title size', selector: TITLE, property: 'css:font-size', expected: '22px', source: 'spec: --text-xl' },
  { item: 'title margin', selector: TITLE, property: 'css:margin-top', expected: '0px', source: 'spec: margin 0' },
  { item: 'title colour', selector: TITLE, property: 'css:color', expected: TEXT, source: 'spec: --color-text' },
  { item: 'title row one line', selector: TAGLINE, property: 'lines', expected: DESKTOP(1), source: 'owner: title row one line; measured: both 1' },
  { item: 'tagline beside the title', selector: TAGLINE, property: 'x', from: { selector: TITLE, edge: 'right' }, expected: DESKTOP(12), source: 'measured: both 12 (--space-3)' },
  { item: 'tagline on the title baseline', selector: TAGLINE, property: 'baseline', from: { selector: TITLE, edge: 'baseline' }, expected: DESKTOP(0), source: 'measured: both 0 (align-items: baseline); its y depends on the font, the baseline does not' },
  { item: 'tagline under the title', selector: TAGLINE, property: 'y', from: { selector: TITLE, edge: 'bottom' }, expected: { 375: 4 }, source: 'spec: gap --space-1' },
  { item: 'tagline left edge below 48rem', selector: TAGLINE, property: 'x', expected: { 375: 16 }, source: 'spec: first thing in main' },
  { item: 'tagline size', selector: TAGLINE, property: 'css:font-size', expected: '16px', source: 'spec: --text-base' },
  { item: 'tagline colour', selector: TAGLINE, property: 'css:color', expected: MUTED, source: 'spec: --color-muted' },

  // Key panel. PDF OCR leaves 12 px above it, PDF Chat 16: 16 (--space-4) is the gap
  // both apps leave under it and the main padding, so the list uses it on both sides.
  { item: 'key panel left edge', selector: PANEL, property: 'x', expected: BOX_X, source: 'spec: full content width' },
  { item: 'key panel width', selector: PANEL, property: 'width', expected: BOX_W, source: 'spec: full content width' },
  { item: 'key panel under the title row', selector: PANEL, property: 'y', from: { selector: TITLE, edge: 'bottom' }, expected: DESKTOP(16), source: 'measured: PDF Chat 16, PDF OCR 12; 16 = the gap under the panel in both' },
  { item: 'key panel under the tagline', selector: PANEL, property: 'y', from: { selector: TAGLINE, edge: 'bottom' }, expected: { 375: 16 }, source: 'measured: PDF Chat 16, PDF OCR 12 (as above)' },
  { item: 'key panel padding', selector: PANEL, property: 'css:padding', expected: '16px', source: 'spec: Key panel, --space-4' },
  { item: 'key panel border', selector: PANEL, property: 'css:border-top-width', expected: '1px', source: 'spec: Key panel' },
  { item: 'key panel radius', selector: PANEL, property: 'css:border-radius', expected: '14px', source: 'spec: --radius-lg' },
  { item: 'key panel gap', selector: PANEL, property: 'css:row-gap', expected: '12px', source: 'spec: --space-3' },
  { item: 'key panel fill', selector: PANEL, property: 'css:background-color', expected: SURFACE, source: 'spec: --color-surface' },
  { item: 'key panel border colour', selector: PANEL, property: 'css:border-top-color', expected: BORDER, source: 'spec: --color-border' },

  // Notice: the panel's first line.
  { item: 'notice inside the panel', selector: NOTICE, property: 'x', from: { selector: PANEL, edge: 'x' }, expected: 17, source: 'spec: row 1 (border 1 + padding 16)' },
  { item: 'notice first', selector: NOTICE, property: 'y', from: { selector: PANEL, edge: 'y' }, expected: 17, source: 'spec: row 1 (border 1 + padding 16)' },
  { item: 'notice text', selector: NOTICE, property: 'text', expected: /^Public demo: /, source: 'spec: Public notice (each app keeps its own sentences)' },
  { item: 'notice size', selector: NOTICE, property: 'css:font-size', expected: '14px', source: 'spec: --text-sm' },
  { item: 'notice colour', selector: NOTICE, property: 'css:color', expected: MUTED, source: 'spec: --color-muted' },
  { item: 'notice no fill', selector: NOTICE, property: 'css:background-color', expected: NONE, source: 'spec: no background' },
  { item: 'notice no border', selector: NOTICE, property: 'css:border-top-width', expected: '0px', source: 'spec: no border' },

  // Cards: every panel in main.
  { item: 'card padding', selector: 'main .panel', all: true, property: 'css:padding', expected: '16px', source: 'spec: panels --space-4 (measured: both 16 on every card)' },
  { item: 'card border', selector: 'main .panel', all: true, property: 'css:border-top-width', expected: '1px', source: 'spec: panels' },
  { item: 'card radius', selector: 'main .panel', all: true, property: 'css:border-radius', expected: '14px', source: 'spec: --radius-lg' },
  { item: 'card fill', selector: 'main .panel', all: true, property: 'css:background-color', expected: SURFACE, source: 'spec: --color-surface' },

  // Footer. PDF OCR starts its text 16 px further out (its row is 1248 px): the spec
  // puts the padding inside the 1216 px row, as PDF Chat and Translate do.
  { item: 'footer full width', selector: FOOTER, property: 'width', expected: { 375: 375, 1280: 1280, 1600: 1600, 2000: 2000 }, source: 'spec: Footer' },
  { item: 'footer top border', selector: FOOTER, property: 'css:border-top-width', expected: '1px', source: 'spec: Footer' },
  { item: 'footer border colour', selector: FOOTER, property: 'css:border-top-color', expected: BORDER, source: 'spec: --color-border' },
  { item: 'footer text size', selector: FOOTER, property: 'css:font-size', expected: '14px', source: 'spec: --text-sm' },
  { item: 'footer text colour', selector: FOOTER, property: 'css:color', expected: MUTED, source: 'spec: --color-muted' },
  { item: 'footer row left edge', selector: FOOTER_ROW, property: 'x', expected: ROW_X, source: 'spec: 76rem centred, padding inside' },
  { item: 'footer row width', selector: FOOTER_ROW, property: 'width', expected: ROW_W, source: 'spec: 76rem centred, padding inside' },
  { item: 'footer text left edge', selector: COPY, property: 'x', expected: { 1280: 48, 1600: 208, 2000: 408 }, source: 'spec: padding 1rem inside the row; operator check EST-10052' },
  { item: 'footer text centred below 48rem', selector: COPY, property: 'centerX', expected: { 375: 187.5 }, source: 'spec: a centred column below 48rem' },
  { item: 'footer text', selector: COPY, property: 'text', expected: /^© \d{4}–\d{4} Sam Estrin · MIT License$/, source: 'spec: Footer, left' },
  { item: 'footer licence link', selector: 'footer a[href$="/blob/main/LICENSE"]', property: 'text', expected: 'MIT License', source: 'spec: a link to the repo LICENSE on GitHub' },
  { item: 'footer links at the right', selector: FOOTER_NAV, property: 'right', expected: { 1280: INSET_RIGHT[1280], 1600: INSET_RIGHT[1600], 2000: INSET_RIGHT[2000] }, source: 'spec: links row right, padding 1rem' },
  { item: 'footer links on the text line', selector: FOOTER_NAV, property: 'y', from: { selector: COPY, edge: 'y' }, expected: DESKTOP(0), source: 'spec: one row from 48rem' },
  { item: 'footer links centred below 48rem', selector: FOOTER_NAV, property: 'centerX', expected: { 375: 187.5 }, source: 'spec: a centred column below 48rem' },
  { item: 'footer links under the text', selector: FOOTER_NAV, property: 'y', from: { selector: COPY, edge: 'bottom' }, expected: { 375: 12 }, source: 'spec: column gap --space-3' },
]

/** The expected value of a row at one width and theme, or undefined if it does not apply there. */
export function expectedAt(
  row: ShellRow,
  width: ShellWidth,
  theme: ShellTheme,
): number | string | boolean | RegExp | undefined {
  const e = row.expected
  if (e === null || typeof e !== 'object' || e instanceof RegExp) return e
  const byKey = e as Record<string, number | string | boolean | RegExp | undefined>
  return theme in byKey ? byKey[theme] : byKey[width]
}

interface Measured {
  x: number
  y: number
  width: number
  height: number
  baseline: number
  visible: boolean
  lines: number
  text: string
  count: number
  overflowX: number
  css: string
}

async function measure(page: Page, selector: string, cssName: string, count: string) {
  return page.locator(selector).evaluateAll(
    (elements, [cssName, count]): Measured[] =>
      elements.map((el) => {
        const box = el.getBoundingClientRect()
        const style = getComputedStyle(el)
        const range = document.createRange()
        range.selectNodeContents(el)
        const rects = [...range.getClientRects()].filter((r) => r.width > 0)
        // An empty inline-block sits with its bottom on the baseline of the line it is on.
        const probe = document.createElement('span')
        probe.style.cssText = 'display:inline-block;width:0;height:0'
        el.prepend(probe)
        const baseline = probe.getBoundingClientRect().bottom
        probe.remove()
        return {
          x: box.x,
          y: box.y,
          width: box.width,
          height: box.height,
          baseline,
          visible: box.width > 0 && box.height > 0 && style.visibility !== 'hidden',
          lines: new Set(rects.map((r) => Math.round(r.top))).size,
          text: (el.textContent ?? '').replace(/\s+/g, ' ').trim(),
          count: count ? el.querySelectorAll(count).length : 0,
          overflowX: el.scrollWidth - el.clientWidth,
          css: cssName ? style.getPropertyValue(cssName) : '',
        }
      }),
    [cssName, count] as const,
  )
}

function read(m: Measured, property: string): number | string | boolean {
  switch (property) {
    case 'right':
      return m.x + m.width
    case 'bottom':
      return m.y + m.height
    case 'centerX':
      return m.x + m.width / 2
    case 'centerY':
      return m.y + m.height / 2
    default:
      return property.startsWith('css:') ? m.css : m[property as keyof Measured]
  }
}

const EDGES = { x: 'x', y: 'y', right: 'right', bottom: 'bottom', baseline: 'baseline' } as const
// Sub-pixel layout differs a little between machines; anything past half a pixel is a difference.
const TOLERANCE = 0.5

/**
 * Every row that does not hold on the page as it is now, as `item: got X, want Y`.
 * An empty list is a pass. Load the page at `width` in `theme` before calling it.
 */
export async function shellDifferences(
  page: Page,
  width: ShellWidth,
  theme: ShellTheme,
): Promise<string[]> {
  const differences: string[] = []
  for (const row of SHELL) {
    const want = expectedAt(row, width, theme)
    if (want === undefined) continue
    const cssName = row.property.startsWith('css:') ? row.property.slice(4) : ''
    const found = await measure(page, row.selector, cssName, row.count ?? '')
    if (found.length === 0) {
      differences.push(`${row.item}: no element matches ${row.selector}`)
      continue
    }
    let base = 0
    if (row.from) {
      const [other] = await measure(page, row.from.selector, '', '')
      if (!other) {
        differences.push(`${row.item}: no element matches ${row.from.selector}`)
        continue
      }
      base = read(other, EDGES[row.from.edge]) as number
    }
    for (const [i, m] of (row.all ? found : found.slice(0, 1)).entries()) {
      const raw = read(m, row.property)
      const got = typeof raw === 'number' ? raw - base : raw
      const ok =
        want instanceof RegExp
          ? want.test(String(got))
          : typeof want === 'number' && typeof got === 'number'
            ? Math.abs(got - want) <= TOLERANCE
            : got === want
      if (!ok) {
        const which = row.all && found.length > 1 ? ` (match ${i + 1} of ${found.length})` : ''
        const shown = typeof got === 'number' ? Math.round(got * 10) / 10 : JSON.stringify(got)
        differences.push(`${row.item}${which}: got ${shown}, want ${want} [${row.selector} ${row.property}]`)
      }
    }
  }
  return differences
}
