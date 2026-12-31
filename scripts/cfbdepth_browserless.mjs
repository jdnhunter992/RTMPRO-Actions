// Runs in Browserless /function. Only navigate to the public team report.
// Inspect the specific response the page itself loads, including in its iframe.
export default async ({ page, context }) => {
  const origin = 'https://cfbdepth.com'
  const result = data => ({type: 'application/json', data})
  const navigation = {waitUntil: 'domcontentloaded', timeout: 14000}
  if (context.registry) {
    const response = await page.goto(origin + '/team-pages/team-config.js?v=1', navigation)
    return result({status: response?.status(), text: response?.ok() ? await response.text() : ''})
  }

  async function report({slug, spreadsheetId, injuryReport}) {
    const route = origin + '/' + slug + '/injury-status'
    const sheet = page.waitForResponse(response => {
      const url = new URL(response.url())
      return url.origin === origin && url.pathname.endsWith('/sheets/' + spreadsheetId + '/data')
        && url.searchParams.get('gid') === String(injuryReport)
    }, {timeout: 14000}).catch(() => null)
    const doc = await page.goto(route, navigation).catch(() => null)
    if (!doc || !doc.ok()) return {slug, status: doc?.status() || 0}
    if (new URL(page.url()).pathname.replace(/\/$/, '') !== '/' + slug + '/injury-status')
      return {slug, status: 403}
    const response = await sheet
    if (!response) {
      for (const frame of page.frames()) {
        if (!frame.url().startsWith(origin + '/')) continue
        const denied = await frame.evaluate(() =>
          /data service returned (401|403)|automated data access is restricted|sign in to (view|access)/i
            .test(document.body?.innerText || '')
        ).catch(() => false)
        if (denied) return {slug, status: 403}
      }
      return {slug, status: 0}
    }
    if (!response.ok()) return {slug, status: response.status()}
    const payload = await response.json().catch(() => null)
    if (/access is restricted|verified members|sign in required/i.test(payload?.error || ''))
      return {slug, status: 403}
    if (payload?.success !== true || !Array.isArray(payload.rows)) return {slug, status: 502}
    return {slug, status: 200, payload: {success: true, rows: payload.rows, timestamp: payload.timestamp}}
  }

  const reports = []
  const started = Date.now()
  // Reuse a browser for a few sequential pages. Never retry an access denial.
  for (const team of context.teams) {
    const row = await report(team)
    reports.push(row)
    if ([401, 403, 429].includes(row.status) || Date.now() - started >= 11000) break
  }
  return result({reports})
}
