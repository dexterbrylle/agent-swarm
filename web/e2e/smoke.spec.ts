import { test as base, expect } from "@playwright/test";

const HOSTILE = '<img src=x onerror="window.__pwned=1"><script>window.__pwned=1</script>';
const appUrl = () => process.env.ASW_E2E_URL!;

// Every test that uses the page also fails on anything the browser complains about.
const test = base.extend({
  page: async ({ page }, use) => {
    const problems: string[] = [];
    page.on("console", (message) => {
      if (message.type() === "error") problems.push(`console: ${message.text()}`);
    });
    page.on("pageerror", (error) => problems.push(`uncaught: ${error.message}`));
    page.on("requestfailed", (request) =>
      problems.push(`failed: ${request.url()} ${request.failure()?.errorText}`),
    );
    page.on("response", (response) => {
      if (response.status() >= 400) problems.push(`HTTP ${response.status()}: ${response.url()}`);
    });
    await page.addInitScript(() => {
      document.addEventListener("securitypolicyviolation", (event) =>
        console.error(`CSP violation: ${event.violatedDirective} ${event.blockedURI}`),
      );
    });
    await use(page);
    expect(problems).toEqual([]);
  },
});

test("shows the mission and its workers, with hostile text kept as text", async ({ page }) => {
  const response = await page.goto(appUrl());
  expect(response!.headers()["content-security-policy"]).toContain("default-src 'self'");

  await expect(page.getByRole("heading", { level: 1 })).toHaveText(`Harden sessions ${HOSTILE}`);
  for (const role of ["coder-1", "scout-1", "worker-2"]) {
    await expect(page.getByRole("button", { name: `Open worker ${role}` }).first()).toBeVisible();
  }
  await expect
    .poll(() =>
      page.evaluate(async () => {
        await document.fonts.ready;
        return [...document.images].every((image) => image.complete && image.naturalWidth > 0);
      }),
    )
    .toBe(true);

  await page.getByRole("button", { name: "Open worker coder-1" }).first().click();
  const view = page.getByTestId("worker-view");
  await expect(view.getByRole("heading", { name: "coder-1", exact: true })).toBeVisible();
  await expect(view.getByText(`Patched the race ${HOSTILE}`).first()).toBeVisible();

  await expect(page.locator('img[src="x"], #root script')).toHaveCount(0);
  expect(await page.evaluate(() => "__pwned" in window)).toBe(false);
});

test("opens the New swarm dialog and closes it with Escape", async ({ page }) => {
  await page.goto(appUrl());
  const trigger = page.getByRole("button", { name: "New swarm", exact: true });
  await trigger.click();
  const dialog = page.getByRole("dialog", { name: "New swarm" });
  await expect(dialog).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(trigger).toBeFocused();
});

for (const [name, viewport] of [
  ["desktop", { width: 1440, height: 900 }],
  ["narrow", { width: 390, height: 844 }],
] as const) {
  test(`has no horizontal overflow at ${name} width`, async ({ page }) => {
    await page.setViewportSize(viewport);
    await page.goto(appUrl());
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    // The root elements use overflow-x: clip, so scrollWidth cannot show this: measure the boxes.
    const overflowing = await page.evaluate(() => {
      const width = document.documentElement.clientWidth;
      return [...document.querySelectorAll("#root *")]
        .filter((element) => {
          const box = element.getBoundingClientRect();
          if (!box.width || !box.height || box.right <= width + 1) return false;
          for (let parent = element.parentElement; parent && parent.id !== "root"; parent = parent.parentElement) {
            if (getComputedStyle(parent).overflowX !== "visible") return false; // it scrolls or clips this itself
          }
          return true;
        })
        .map((element) => `${element.tagName.toLowerCase()}.${element.getAttribute("class") ?? ""}`);
    });
    expect(overflowing).toEqual([]);
  });
}

test("refuses API requests without the session token", async ({ request }) => {
  const url = new URL("/api/watch", appUrl()).href;
  expect((await request.get(url)).status()).toBe(403);
  expect((await request.get(url, { headers: { Authorization: "Bearer wrong" } })).status()).toBe(403);
});
