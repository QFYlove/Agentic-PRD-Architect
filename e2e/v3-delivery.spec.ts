import { expect, test, type Page } from "@playwright/test";

async function download(page: Page, name: string, suffix: string) {
  const [file] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name, exact: true }).click(),
  ]);
  expect(file.suggestedFilename()).toMatch(new RegExp(`${suffix}\\.md$`));
  const chunks: Buffer[] = [];
  for await (const chunk of (await file.createReadStream())!)
    chunks.push(chunk as Buffer);
  return Buffer.concat(chunks);
}

test("a scoped check is an optional diagnostic for an unfinished draft, not a delivery step", async ({
  page,
  request,
}) => {
  const created = await request.post("/api/v3/projects", {
    data: {
      entry_mode: "review",
      text: "## 费率\n手续费 1.5%。\n## 对账\n按第 1 节计算。",
    },
  });
  expect(created.status()).toBe(201);
  const id = (await created.json()).project.id;
  const url = `/api/v3/projects/${id}`;
  const unfinished = await request.post(`${url}/sections`, {
    data: { title: "归档" },
  });
  expect(unfinished.status()).toBe(201);
  await page.goto(`/#/p/${id}/document`);
  const section = page.locator("section.sec").first();
  await section.hover();
  await section.getByRole("button", { name: "编辑" }).click();
  await section.getByRole("textbox").fill("手续费 15%。");
  await section.getByRole("button", { name: "保存到草稿" }).click();
  await expect(page.getByTestId("toast")).toContainText("已保存到草稿");
  await page
    .locator(".dtool")
    .getByRole("button", { name: "审查", exact: true })
    .click();
  const side = page.getByTestId("side-notes");
  await expect(side).toContainText("这不是发布前的全文审查");
  const affected = await page
    .locator("section.sec")
    .nth(1)
    .getAttribute("data-section");
  const [review] = await Promise.all([
    page.waitForRequest(
      (r) => r.method() === "POST" && r.url().endsWith("/reviews"),
    ),
    side.getByRole("button", { name: "检查受影响的 1 节（可选）" }).click(),
  ]);
  expect(review.postDataJSON()).toEqual({ sections: [affected] });
  await side.getByRole("button", { name: "各角色结论" }).click();
  await expect(side).toContainText("定向复查：第 2 节「对账」");
  await expect(
    page.getByRole("button", { name: /发布为交付稿|发布前审查全文/ }),
  ).toHaveCount(0);
});

for (const width of [390, 1440]) {
  test(`review, publish and read history without leaving the draft (${width}px)`, async ({
    page,
  }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.goto("/");
    await page.getByRole("radio", { name: "审查已有 PRD" }).click();
    const original = "新交易手续费为 1.5%。\n人工例外：历史流水不重算。";
    const updated = original.replace("1.5%", "15%");
    const fullReview = page.getByRole("button", {
      name: "发布前审查全文",
      exact: true,
    });
    const requests: unknown[] = [];
    page.on("request", (req) => {
      if (req.method() === "POST" && req.url().endsWith("/reviews")) {
        requests.push(req.postDataJSON());
      }
    });
    await page
      .getByLabel("项目输入")
      .fill(
        `# 结算\n## 费率\n${original}\n## 对账\n对账时按第 1 节的费率计算。`,
      );
    await page.getByRole("button", { name: "导入 PRD", exact: true }).click();
    await expect(page.getByRole("button", { name: "保存版本" })).toHaveCount(0);
    await expect(
      page.getByRole("button", { name: "发布为交付稿" }),
    ).toHaveCount(0);
    await fullReview.click();
    await page.getByRole("button", { name: "发布为交付稿" }).click();
    const first = await download(page, "下载交付稿", "-v1");
    expect(first.toString()).toContain(original);

    const section = page.locator("section.sec").first();
    await section.hover();
    await section.getByRole("button", { name: "编辑" }).click();
    await section.getByRole("textbox").fill(updated);
    const openHistory = page.getByRole("button", { name: "版本记录" });
    await openHistory.click();
    const history = page.getByRole("dialog", { name: "版本记录" });
    await history.getByRole("button", { name: /^v1 · 当前交付稿/ }).click();
    await expect(
      history.getByRole("region", { name: "v1 只读预览" }),
    ).toContainText("1.5%");
    await expect(
      history.getByRole("button", { name: "下载当前草稿" }),
    ).toBeDisabled();
    expect(await download(page, "下载 v1", "-v1")).toEqual(first);
    await page.keyboard.press("Escape");
    await expect(history).toHaveCount(0);
    await expect(openHistory).toBeFocused();
    await expect(section.getByRole("textbox")).toHaveValue(updated);
    await section.getByRole("button", { name: "保存到草稿" }).click();
    await expect(page.getByTestId("toast")).toContainText("已保存到草稿");
    await expect(
      page.getByRole("button", { name: /复查这些章节/ }),
    ).toHaveCount(0);
    const affected = page.locator("section.sec").nth(1);
    await expect(affected).toContainText("改动可能影响本节");
    // Saving is durable before any review and never starts a model job.
    await page.reload();
    await expect(section).toContainText("15%");
    await expect(affected).toContainText("改动可能影响本节");
    expect(requests).toEqual([{}]);
    await expect(
      page.getByText("有未发布的修改 · 交付稿仍是 v1"),
    ).toBeVisible();
    await openHistory.click();
    expect(
      (await download(page, "下载当前草稿", "-draft")).toString(),
    ).toContain(updated);
    await history.getByRole("button", { name: "关闭" }).click();
    await fullReview.click();
    await expect(
      page.getByRole("button", { name: "更新交付稿" }),
    ).toBeEnabled();
    await expect(
      page.getByText("有未发布的修改 · 交付稿仍是 v1"),
    ).toBeVisible();
    await expect(affected).not.toContainText("改动可能影响本节");
    await expect(fullReview).toHaveCount(0);
    await page.getByRole("button", { name: "更新交付稿" }).click();
    expect(requests).toEqual([{}, {}]); // one full review per draft, never a scoped preflight
    await page.reload();
    expect((await download(page, "下载交付稿", "-v2")).toString()).toContain(
      updated,
    );
    await openHistory.click();
    await expect(
      history.getByRole("button", { name: /^v2 · 当前交付稿/ }),
    ).toBeVisible();
    await history.getByRole("button", { name: "对比 v1" }).click();
    await expect(history.locator(".diff__line--add")).toContainText("15%");
    await history.getByRole("button", { name: /^v1 / }).click();
    expect(await download(page, "下载 v1", "-v1")).toEqual(first);
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth,
      ),
    ).toBe(true);
  });
}
