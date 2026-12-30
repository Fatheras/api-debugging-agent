import { expect, test } from "@playwright/test";
import {
  assertLoopbackDemoUrl,
  assertManagedDemoReady,
  assertResponsiveAndAccessible,
  createConsoleErrorTracker,
  readOperatorToken,
  unlockConsole,
} from "./demoControl";

test.describe("non-destructive managed demo smoke", () => {
  test("verifies loopback target, readiness, scripted mode, auth shell, and responsive layout", async ({
    page,
    baseURL,
  }) => {
    assertLoopbackDemoUrl(baseURL);
    const status = assertManagedDemoReady();
    expect(status.seedSeq).not.toBeNull();
    const token = readOperatorToken();
    const tracker = createConsoleErrorTracker(page, token);

    await page.goto("/");
    await expect(page.getByRole("heading", { name: "API Debugging Agent" })).toBeVisible();
    await expect(page.getByText("DB: passed")).toBeVisible();
    await expect(page.getByText("MCP: passed")).toBeVisible();
    await expect(page.getByText("Synthetic Integration Lab")).toBeVisible();

    // Check unauthenticated layout before unlocking (no token value entered).
    await expect(page.getByLabel("Operator Bearer Credential")).toBeVisible();
    const startSubmitBtn = page.locator("main").getByRole("button", { name: "Start Investigation", exact: true });
    await expect(startSubmitBtn).toBeDisabled();
    await assertResponsiveAndAccessible(page, "smoke-auth", token, { captureScreenshots: false });

    // Unlock and inspect start view without enqueueing or resetting any data.
    await unlockConsole(page, token);
    const fillPresetBtn = page.getByRole("button", { name: "Fill webhook demo", exact: true });
    await expect(fillPresetBtn).toBeVisible();
    await expect(startSubmitBtn).toBeEnabled();
    await assertResponsiveAndAccessible(page, "smoke-start", token, { captureScreenshots: true });

    // Verify real keyboard Tab progression, visible focus rings, and keyboard activation via Enter.
    await page.locator("body").click({ position: { x: 2, y: 2 } });
    const visited: Array<{ tag: string; label: string; outlineWidth: number; outlineStyle: string; focusVisible: boolean }> = [];
    for (let step = 0; step < 6; step += 1) {
      await page.keyboard.press("Tab");
      const info = await page.evaluate(() => {
        const el = document.activeElement as HTMLElement | null;
        if (!el || el === document.body) return null;
        const cs = window.getComputedStyle(el);
        return {
          tag: el.tagName.toLowerCase(),
          label: (el.getAttribute("aria-label") ?? el.textContent ?? el.getAttribute("id") ?? "").trim().slice(0, 60),
          outlineWidth: parseFloat(cs.outlineWidth),
          outlineStyle: cs.outlineStyle,
          focusVisible: el.matches(":focus-visible"),
        };
      });
      if (info) {
        visited.push(info);
      }
    }
    expect(visited.length).toBeGreaterThanOrEqual(5);
    expect(new Set(visited.map((v) => `${v.tag}:${v.label}`)).size).toBeGreaterThanOrEqual(4);
    for (const item of visited) {
      expect(item.focusVisible, `Expected :focus-visible on ${item.tag}:${item.label}`).toBe(true);
      expect(item.outlineStyle, `Missing focus outline style on ${item.tag}:${item.label}`).not.toBe("none");
      expect(item.outlineWidth, `Missing focus outline width on ${item.tag}:${item.label}`).toBeGreaterThan(0);
    }

    // Navigate via Tab until Fill webhook demo is focused, then activate solely with Enter.
    let reachedPreset = false;
    for (let i = 0; i < 10; i += 1) {
      const label = await page.evaluate(() => (document.activeElement?.textContent ?? "").trim());
      if (label === "Fill webhook demo") {
        reachedPreset = true;
        break;
      }
      await page.keyboard.press("Tab");
    }
    expect(reachedPreset, "Could not reach 'Fill webhook demo' using keyboard Tab").toBe(true);
    await page.keyboard.press("Enter");
    await expect(page.getByLabel(/Customer-visible symptom/i)).toHaveValue(
      "A customer event is missing from the sync.",
    );
    await expect(page.getByLabel(/Expected Event/i)).toHaveValue("unspecified");

    tracker.assertClean();
  });
});
