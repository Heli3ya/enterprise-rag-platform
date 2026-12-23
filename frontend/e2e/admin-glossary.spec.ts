import { expect, test, type Page } from "@playwright/test";

/**
 * Sub-task 3 — the Domain Glossary section of the admin panel.
 *
 * The backend is mocked so the test verifies the panel contract: search
 * sends `?search=`, the add/edit form posts the right payload, and the
 * import button uploads a CSV/Excel file to `/api/glossary/import/`.
 */

const FAKE_TOKEN = "eyJhbGciOiJub25lIn0.eyJleHAiOjQwMDAwMDAwMDB9.signature";

const analyticsPayload = {
	total_documents: 3,
	total_file_size_bytes: 1024,
	total_searches: 10,
	departments: [
		{
			department_id: 2,
			department_name: "HR",
			document_count: 3,
			file_size_bytes: 1024,
			search_count: 10,
		},
	],
	recent_searches: [],
};

function entry(id: number, term: string, synonyms: string[], departmentId: number | null = null) {
	return {
		id,
		tenant_id: 1,
		department_id: departmentId,
		term,
		synonyms,
		definition: `${term} definition`,
		created_at: "2026-12-23T10:00:00Z",
		updated_at: "2026-12-23T10:00:00Z",
	};
}

async function signInAsAdmin(page: Page) {
	await page.addInitScript(
		([access, refresh]) => {
			localStorage.setItem("access_token", access);
			localStorage.setItem("refresh_token", refresh);
		},
		[FAKE_TOKEN, "e2e-refresh-token"],
	);
}

async function mockAdminSurface(
	page: Page,
	options: {
		entries?: ReturnType<typeof entry>[];
		onGlossaryGet?: (url: URL) => void;
		onSave?: (method: string, url: URL, body: unknown) => void;
		onImport?: (body: string) => void;
	} = {},
) {
	await page.route(/\/auth\/me\/?/, async (route) => {
		await route.fulfill({
			status: 200,
			contentType: "application/json",
			body: JSON.stringify({
				id: 1,
				username: "e2e-admin",
				role: "Admin",
				department_id: 2,
				department_name: "HR",
				tenant_id: 1,
				tenant_name: "E2E Org",
			}),
		});
	});

	await page.route(/\/admin\/analytics\//, async (route) => {
		await route.fulfill({
			status: 200,
			contentType: "application/json",
			body: JSON.stringify(analyticsPayload),
		});
	});

	await page.route(/\/admin\/quality-metrics\//, async (route) => {
		await route.fulfill({
			status: 200,
			contentType: "application/json",
			body: JSON.stringify({
				window: { days: 30, date_from: "2026-11-23", date_to: "2026-12-23", granularity: "day" },
				totals: {
					answers: 0,
					rated: 0,
					positive: 0,
					negative: 0,
					satisfaction_rate: null,
					response_rate: 0,
					positive_share_of_answers: 0,
					negative_with_comment: 0,
				},
				trend: [],
				by_department: [],
			}),
		});
	});

	await page.route(/\/admin\/quality-feedback\//, async (route) => {
		await route.fulfill({
			status: 200,
			contentType: "application/json",
			body: JSON.stringify({ count: 0, next: null, previous: null, results: [] }),
		});
	});

	await page.route(/\/glossary\/import\//, async (route) => {
		options.onImport?.(route.request().postData() || "");
		await route.fulfill({
			status: 200,
			contentType: "application/json",
			body: JSON.stringify({ created: 2, updated: 0, skipped: 0, errors: [] }),
		});
	});

	await page.route(/\/glossary\/(?:\d+\/)?(?:\?.*)?$/, async (route) => {
		const url = new URL(route.request().url());
		const method = route.request().method();

		if (method === "GET") {
			options.onGlossaryGet?.(url);
			const all = options.entries ?? [entry(1, "مدیریت پروژه", ["PMC", "PM"])];
			const search = (url.searchParams.get("search") || "").trim().toLowerCase();
			const matched = search
				? all.filter(
						(item) =>
							item.term.toLowerCase().includes(search) ||
							item.synonyms.some((s) => s.toLowerCase().includes(search)),
					)
				: all;
			await route.fulfill({
				status: 200,
				contentType: "application/json",
				body: JSON.stringify({
					count: matched.length,
					next: null,
					previous: null,
					results: matched,
				}),
			});
			return;
		}

		options.onSave?.(method, url, JSON.parse(route.request().postData() || "{}"));
		await route.fulfill({
			status: method === "POST" ? 201 : 200,
			contentType: "application/json",
			body: JSON.stringify(entry(9, "New term", ["NT"])),
		});
	});
}

test("the glossary table is searchable and shows synonyms", async ({ page }) => {
	let glossaryUrl: URL | null = null;

	await signInAsAdmin(page);
	await mockAdminSurface(page, {
		entries: [
			entry(1, "مدیریت پروژه", ["PMC", "PM"]),
			entry(2, "قرارداد منابع انسانی", ["HRC"], 2),
		],
		onGlossaryGet: (url) => {
			if (url.searchParams.has("search")) glossaryUrl = url;
		},
	});

	await page.goto("/admin");

	const manager = page.getByTestId("glossary-manager");
	await expect(manager).toBeVisible();
	await expect(page.getByTestId("glossary-row")).toHaveCount(2);
	await expect(manager).toContainText("PMC");

	await page.getByTestId("glossary-search").fill("HRC");
	await expect(page.getByTestId("glossary-row")).toHaveCount(1);
	await expect(page.getByTestId("glossary-row")).toContainText("قرارداد منابع انسانی");
	expect((glossaryUrl as URL | null)?.searchParams.get("search")).toBe("HRC");
});

test("the add form posts term, synonyms and definition", async ({ page }) => {
	let saved: { method: string; body: unknown } | null = null;

	await signInAsAdmin(page);
	await mockAdminSurface(page, {
		entries: [],
		onSave: (method, _url, body) => {
			saved = { method, body };
		},
	});

	await page.goto("/admin");
	await expect(page.getByTestId("glossary-empty")).toBeVisible();

	await page.getByTestId("glossary-add-button").click();
	await page.getByTestId("glossary-term-input").fill("مدیریت پروژه");
	await page.getByTestId("glossary-synonyms-input").fill("PMC, PM");
	await page.getByTestId("glossary-definition-input").fill("فرآیند کنترل پروژه");
	await page.getByTestId("glossary-save-button").click();

	await expect(page.getByTestId("glossary-form")).toBeHidden();
	const savedEntry = saved as { method: string; body: unknown } | null;
	expect(savedEntry?.method).toBe("POST");
	expect(savedEntry?.body).toEqual({
		term: "مدیریت پروژه",
		synonyms: "PMC, PM",
		definition: "فرآیند کنترل پروژه",
		department_id: null,
	});
});

test("the import button uploads a file and reports the summary", async ({ page }) => {
	let importBody = "";

	await signInAsAdmin(page);
	await mockAdminSurface(page, {
		entries: [],
		onImport: (body) => {
			importBody = body;
		},
	});

	await page.goto("/admin");

	await page.getByTestId("glossary-import-input").setInputFiles({
		name: "terms.csv",
		mimeType: "text/csv",
		buffer: Buffer.from("term,synonyms,definition\nPMC,مدیریت پروژه,توضیح\n"),
	});

	await expect(page.getByTestId("glossary-import-summary")).toBeVisible();
	await expect(page.getByTestId("glossary-import-summary")).toContainText("Imported 2 new");
	expect(importBody).toContain('name="file"');
	expect(importBody).toContain("term,synonyms,definition");
});
