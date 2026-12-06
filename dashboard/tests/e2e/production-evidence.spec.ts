import { expect, test } from '@playwright/test';
import { installCityFixture } from './fixtures/city';

test('production inspector binds supplier stock, capital, costs and output to historical tick', async ({page}) => {
  await installCityFixture(page,{agents:8,places:3,productionNetwork:true});
  await page.goto('/runs/city-fixture/world?view=atlas&population=all&place=2&tick=1');
  const production=page.getByRole('region',{name:'Production evidence'});
  await expect(production).toBeVisible();
  await expect(production).toContainText('0 produced / 6 labor-supported units');
  await expect(production).toContainText('12 units · 2 per output');
  await expect(production).toContainText('18 lifetime output units left');
  await page.goto('/runs/city-fixture/world?view=atlas&population=all&place=2&tick=2');
  await expect(production).toContainText('6 produced / 6 labor-supported units');
  await expect(production.locator('dt').filter({hasText:/input stock$/}).locator('..').locator('dd')).toHaveText('0 units · 2 per output');
  await expect(production).toContainText('12 lifetime output units left');
  await expect(production).toContainText('240 + 30 USD cents');
  await expect(production).toContainText('12 delivered · 240 USD cents paid');
  await expect(production).toContainText('0 supplier · 2 retail units');
  const values=production.locator('dd');
  const fits=()=>values.evaluateAll(rows=>rows.length>=8 && rows.every(row=>
    getComputedStyle(row).whiteSpace!=='nowrap' && row.scrollWidth<=row.clientWidth));
  expect(await fits()).toBeTruthy();
  await page.setViewportSize({width:390,height:844});
  await expect(production).toBeVisible();
  expect(await fits()).toBeTruthy();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBeTruthy();
});
