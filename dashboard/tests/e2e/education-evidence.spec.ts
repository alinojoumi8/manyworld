import { expect, test } from '@playwright/test';
import { installCityFixture } from './fixtures/city';

test('school inspector follows the selected historical tick and keeps funding aggregate', async ({page}) => {
  await installCityFixture(page,{agents:8,places:3,education:true});
  await page.goto('/runs/city-fixture/world?view=atlas&population=all&place=2&tick=1');
  const school=page.getByRole('region',{name:'School evidence'});
  await expect(school).toBeVisible();
  await expect(school).toContainText('0 accepted · 0 refused');
  await expect(school).toContainText('0 prepaid · 0 earned · 0 refunded · 0 in escrow');
  await page.goto('/runs/city-fixture/world?view=atlas&population=all&place=2&tick=2');
  await expect(school).toContainText('2 accepted · 1 refused');
  await expect(school).toContainText('400 prepaid · 200 earned · 0 refunded · 200 in escrow');
  await expect(school).toContainText('No pupil or payer identities');
  expect(await school.locator('dd').evaluateAll(rows=>rows.every(row=>
    getComputedStyle(row).whiteSpace!=='nowrap' && row.scrollWidth<=row.clientWidth))).toBeTruthy();
  await page.setViewportSize({width:390,height:844});
  await expect(school).toBeVisible();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBeTruthy();
});
