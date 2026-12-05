import { expect, test } from '@playwright/test'
import { SHELL_HEIGHT, SHELL_THEMES, SHELL_WIDTHS, shellDifferences } from './shell-spec'

// AC5 of epic 11 as a measured test (owner, EST-10068): PDF OCR against the shell
// list in shell-spec.ts, the same file PDF Chat and Translate check themselves against.
// Any row that does not hold fails the test, with every difference listed.

for (const theme of SHELL_THEMES) {
  for (const width of SHELL_WIDTHS) {
    test(`shell list: PDF OCR at ${width} px in the ${theme} theme matches every row`, async ({ page }) => {
      await page.setViewportSize({ width, height: SHELL_HEIGHT })
      await page.emulateMedia({ colorScheme: theme })
      await page.goto('/')
      await expect(page.getByRole('region', { name: 'Model access' })).toBeVisible()
      await expect(page.locator('#notice')).toBeVisible()

      expect(await shellDifferences(page, width, theme)).toEqual([])
    })
  }
}
