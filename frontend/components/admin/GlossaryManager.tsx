"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import api from "../../lib/api";
import { useT } from "../PreferencesProvider";

export type GlossaryEntry = {
	id: number;
	tenant_id: number;
	department_id: number | null;
	term: string;
	synonyms: string[];
	definition: string;
	created_at: string | null;
	updated_at: string | null;
};

type GlossaryPage = {
	count: number;
	next: string | null;
	previous: string | null;
	results: GlossaryEntry[];
};

type DepartmentOption = {
	department_id: number;
	department_name: string;
};

type ImportSummary = {
	created: number;
	updated: number;
	skipped: number;
	errors: { row: number; message: string }[];
};

type Props = {
	departments: DepartmentOption[];
};

function errorMessage(err: unknown, fallback: string): string {
	if (
		typeof err === "object" &&
		err !== null &&
		"response" in err &&
		typeof err.response === "object" &&
		err.response !== null &&
		"data" in err.response
	) {
		const data = err.response.data as { error?: string; detail?: string };
		if (data?.error) return data.error;
		if (data?.detail) return data.detail;
	}
	return fallback;
}

export default function GlossaryManager({ departments }: Props) {
	const t = useT();
	const [entries, setEntries] = useState<GlossaryEntry[]>([]);
	const [count, setCount] = useState(0);
	const [page, setPage] = useState(1);
	const [search, setSearch] = useState("");
	const [loading, setLoading] = useState(true);
	const [error, setError] = useState("");

	const [editing, setEditing] = useState<GlossaryEntry | null>(null);
	const [formOpen, setFormOpen] = useState(false);
	const [term, setTerm] = useState("");
	const [synonyms, setSynonyms] = useState("");
	const [definition, setDefinition] = useState("");
	const [departmentId, setDepartmentId] = useState("");
	const [saving, setSaving] = useState(false);
	const [formError, setFormError] = useState("");

	const [importing, setImporting] = useState(false);
	const [importSummary, setImportSummary] = useState<ImportSummary | null>(
		null,
	);
	const [importError, setImportError] = useState("");
	const fileInputRef = useRef<HTMLInputElement>(null);

	const loadEntries = useCallback(async () => {
		setLoading(true);
		setError("");

		try {
			const params = new URLSearchParams({ page: String(page) });
			if (search.trim()) params.set("search", search.trim());

			const response = await api.get<GlossaryPage>(
				`/glossary/?${params.toString()}`,
			);
			setEntries(response.data.results || []);
			setCount(response.data.count || 0);
		} catch (err) {
			console.error("Failed to load glossary:", err);
			setError(
				errorMessage(
					err,
					t("Could not load the domain glossary. Please try again."),
				),
			);
		} finally {
			setLoading(false);
		}
	}, [page, search, t]);

	useEffect(() => {
		const timer = window.setTimeout(() => {
			void loadEntries();
		}, 200);

		return () => window.clearTimeout(timer);
	}, [loadEntries]);

	function openCreate() {
		setEditing(null);
		setTerm("");
		setSynonyms("");
		setDefinition("");
		setDepartmentId("");
		setFormError("");
		setFormOpen(true);
	}

	function openEdit(entry: GlossaryEntry) {
		setEditing(entry);
		setTerm(entry.term);
		setSynonyms((entry.synonyms || []).join(", "));
		setDefinition(entry.definition || "");
		setDepartmentId(entry.department_id ? String(entry.department_id) : "");
		setFormError("");
		setFormOpen(true);
	}

	async function saveEntry(event: React.FormEvent) {
		event.preventDefault();
		setSaving(true);
		setFormError("");

		const payload = {
			term: term.trim(),
			synonyms,
			definition: definition.trim(),
			department_id: departmentId ? Number(departmentId) : null,
		};

		try {
			if (editing) {
				await api.patch(`/glossary/${editing.id}/`, payload);
			} else {
				await api.post("/glossary/", payload);
			}
			setFormOpen(false);
			setPage(1);
			await loadEntries();
		} catch (err) {
			console.error("Failed to save glossary entry:", err);
			setFormError(
				errorMessage(
					err,
					t("Could not save the glossary entry. Please try again."),
				),
			);
		} finally {
			setSaving(false);
		}
	}

	async function deleteEntry(entry: GlossaryEntry) {
		if (
			!window.confirm(
				t('Delete the glossary term "{term}"?', { term: entry.term }),
			)
		) {
			return;
		}

		try {
			await api.delete(`/glossary/${entry.id}/`);
			await loadEntries();
		} catch (err) {
			console.error("Failed to delete glossary entry:", err);
			setError(
				errorMessage(
					err,
					t("Could not delete the glossary entry. Please try again."),
				),
			);
		}
	}

	async function importFile(event: React.ChangeEvent<HTMLInputElement>) {
		const file = event.target.files?.[0];
		if (!file) return;

		setImporting(true);
		setImportError("");
		setImportSummary(null);

		const formData = new FormData();
		formData.append("file", file);

		try {
			const response = await api.post<Partial<ImportSummary>>(
				"/glossary/import/",
				formData,
				{ headers: { "Content-Type": "multipart/form-data" } },
			);
			const data = response.data ?? {};
			setImportSummary({
				created: Number(data.created) || 0,
				updated: Number(data.updated) || 0,
				skipped: Number(data.skipped) || 0,
				errors: Array.isArray(data.errors) ? data.errors : [],
			});
			setPage(1);
			await loadEntries();
		} catch (err) {
			console.error("Failed to import glossary file:", err);
			setImportError(
				errorMessage(
					err,
					t("Could not import the glossary file. Please try again."),
				),
			);
		} finally {
			setImporting(false);
			if (fileInputRef.current) fileInputRef.current.value = "";
		}
	}

	const totalPages = Math.max(1, Math.ceil(count / 20));

	return (
		<section
			className="rounded-xl border border-gray-200 bg-white p-5 shadow-sm"
			data-testid="glossary-manager"
		>
			<div className="flex flex-col justify-between gap-3 sm:flex-row sm:items-center">
				<div>
					<h2 className="text-lg font-semibold text-gray-800">
						{t("Domain glossary")}
					</h2>
					<p className="mt-1 text-sm text-gray-500">
						{t(
							"Organization-specific terms, abbreviations and synonyms used to expand queries before search",
						)}
					</p>
				</div>

				<div className="flex flex-wrap items-center gap-2">
					<button
						type="button"
						data-testid="glossary-import-button"
						disabled={importing}
						onClick={() => fileInputRef.current?.click()}
						className="rounded-lg border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 hover:bg-gray-100 disabled:opacity-60"
					>
						{importing ? t("Importing...") : t("Import Excel / CSV")}
					</button>
					<input
						ref={fileInputRef}
						type="file"
						accept=".csv,.xlsx,.xls"
						data-testid="glossary-import-input"
						onChange={(event) => void importFile(event)}
						className="hidden"
						aria-label={t("Import Excel / CSV")}
					/>
					<button
						type="button"
						data-testid="glossary-add-button"
						onClick={openCreate}
						className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700"
					>
						{t("Add term")}
					</button>
				</div>
			</div>

			<div className="mt-4 flex flex-wrap items-center gap-3">
				<input
					type="search"
					value={search}
					onChange={(event) => {
						setSearch(event.target.value);
						setPage(1);
					}}
					placeholder={t("Search terms, synonyms or definitions...")}
					aria-label={t("Search terms, synonyms or definitions...")}
					data-testid="glossary-search"
					className="w-full max-w-sm rounded-lg border border-gray-300 px-3 py-2 text-sm text-gray-800 focus:border-blue-500 focus:outline-none"
				/>
				<span className="text-sm text-gray-500" data-testid="glossary-count">
					{t("{count} terms", { count })}
				</span>
			</div>

			{importError && (
				<p className="mt-3 text-sm text-red-600" role="alert">
					{importError}
				</p>
			)}

			{importSummary && (
				<div
					className="mt-3 rounded-lg border border-blue-200 bg-blue-50 p-3 text-sm text-blue-900"
					data-testid="glossary-import-summary"
				>
					<p>
						{t(
							"Imported {created} new, updated {updated}, skipped {skipped}.",
							{
								created: importSummary.created,
								updated: importSummary.updated,
								skipped: importSummary.skipped,
							},
						)}
					</p>
					{importSummary.errors.length > 0 && (
						<ul className="mt-2 list-disc ps-5 text-xs">
							{importSummary.errors.map((item) => (
								<li key={`${item.row}-${item.message}`}>
									{t("Row {row}: {message}", item)}
								</li>
							))}
						</ul>
					)}
				</div>
			)}

			{formOpen && (
				<form
					onSubmit={(event) => void saveEntry(event)}
					className="mt-4 rounded-lg border border-gray-200 bg-gray-50 p-4"
					data-testid="glossary-form"
				>
					<h3 className="text-sm font-semibold text-gray-800">
						{editing ? t("Edit glossary term") : t("Add glossary term")}
					</h3>

					<div className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2">
						<label className="text-sm text-gray-700">
							{t("Canonical term")} *
							<input
								type="text"
								required
								value={term}
								onChange={(event) => setTerm(event.target.value)}
								data-testid="glossary-term-input"
								className="mt-1 w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm text-gray-800"
							/>
						</label>

						<label className="text-sm text-gray-700">
							{t("Synonyms / abbreviations")}
							<input
								type="text"
								value={synonyms}
								onChange={(event) => setSynonyms(event.target.value)}
								placeholder={t("Comma separated, e.g. PMC, PM")}
								data-testid="glossary-synonyms-input"
								className="mt-1 w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm text-gray-800"
							/>
						</label>

						<label className="text-sm text-gray-700">
							{t("Department (optional)")}
							<select
								value={departmentId}
								onChange={(event) => setDepartmentId(event.target.value)}
								data-testid="glossary-department-select"
								className="mt-1 w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm text-gray-800"
							>
								<option value="">{t("Entire organization")}</option>
								{departments.map((dept) => (
									<option key={dept.department_id} value={dept.department_id}>
										{dept.department_name}
									</option>
								))}
							</select>
						</label>

						<label className="text-sm text-gray-700">
							{t("Definition")}
							<textarea
								rows={2}
								value={definition}
								onChange={(event) => setDefinition(event.target.value)}
								data-testid="glossary-definition-input"
								className="mt-1 w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm text-gray-800"
							/>
						</label>
					</div>

					{formError && (
						<p className="mt-2 text-sm text-red-600" role="alert">
							{formError}
						</p>
					)}

					<div className="mt-3 flex items-center gap-2">
						<button
							type="submit"
							disabled={saving}
							data-testid="glossary-save-button"
							className="rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-60"
						>
							{saving ? t("Saving...") : t("Save")}
						</button>
						<button
							type="button"
							onClick={() => setFormOpen(false)}
							className="rounded-lg border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 hover:bg-gray-100"
						>
							{t("Cancel")}
						</button>
					</div>
				</form>
			)}

			{error && (
				<div className="mt-4 flex items-center justify-between gap-3 rounded-lg bg-red-50 p-3 text-sm text-red-700">
					<span>{error}</span>
					<button
						type="button"
						onClick={() => void loadEntries()}
						className="underline"
					>
						{t("Retry")}
					</button>
				</div>
			)}

			{loading ? (
				<p className="mt-4 text-sm text-gray-500">{t("Loading glossary...")}</p>
			) : entries.length > 0 ? (
				<div className="mt-4 overflow-x-auto">
					<table
						className="w-full min-w-[700px] text-start text-sm"
						data-testid="glossary-table"
					>
						<thead>
							<tr className="border-b border-gray-200 text-gray-500">
								<th className="px-3 py-3 font-medium">{t("Canonical term")}</th>
								<th className="px-3 py-3 font-medium">
									{t("Synonyms / abbreviations")}
								</th>
								<th className="px-3 py-3 font-medium">{t("Definition")}</th>
								<th className="px-3 py-3 font-medium">{t("Department")}</th>
								<th className="px-3 py-3 font-medium">{t("Actions")}</th>
							</tr>
						</thead>
						<tbody>
							{entries.map((entry) => {
								const deptName = entry.department_id
									? departments.find(
											(item) => item.department_id === entry.department_id,
										)?.department_name || `#${entry.department_id}`
									: t("Entire organization");

								return (
									<tr
										key={entry.id}
										data-testid="glossary-row"
										className="border-b border-gray-100 last:border-0"
									>
										<td className="px-3 py-3 font-medium text-gray-800">
											{entry.term}
										</td>
										<td className="px-3 py-3 text-gray-600">
											{(entry.synonyms || []).length > 0 ? (
												<div className="flex flex-wrap gap-1">
													{entry.synonyms.map((synonym) => (
														<span
															key={synonym}
															className="rounded bg-blue-50 px-2 py-0.5 text-xs text-blue-700"
														>
															{synonym}
														</span>
													))}
												</div>
											) : (
												"—"
											)}
										</td>
										<td className="max-w-sm whitespace-normal break-words px-3 py-3 text-gray-600">
											{entry.definition || "—"}
										</td>
										<td className="whitespace-nowrap px-3 py-3 text-gray-500">
											{deptName}
										</td>
										<td className="whitespace-nowrap px-3 py-3">
											<button
												type="button"
												data-testid="glossary-edit-button"
												onClick={() => openEdit(entry)}
												className="me-3 text-blue-600 hover:underline"
											>
												{t("Edit")}
											</button>
											<button
												type="button"
												data-testid="glossary-delete-button"
												onClick={() => void deleteEntry(entry)}
												className="text-red-600 hover:underline"
											>
												{t("Delete")}
											</button>
										</td>
									</tr>
								);
							})}
						</tbody>
					</table>

					{totalPages > 1 && (
						<div className="mt-3 flex items-center justify-end gap-3 text-sm">
							<button
								type="button"
								disabled={page <= 1}
								onClick={() => setPage((current) => Math.max(1, current - 1))}
								className="rounded border border-gray-300 px-3 py-1 disabled:opacity-50"
							>
								{t("Previous")}
							</button>
							<span className="text-gray-500">
								{t("Page {page} of {total}", { page, total: totalPages })}
							</span>
							<button
								type="button"
								disabled={page >= totalPages}
								onClick={() =>
									setPage((current) => Math.min(totalPages, current + 1))
								}
								className="rounded border border-gray-300 px-3 py-1 disabled:opacity-50"
							>
								{t("Next")}
							</button>
						</div>
					)}
				</div>
			) : (
				<p className="mt-4 text-sm text-gray-500" data-testid="glossary-empty">
					{t("No glossary terms yet. Add a term or import an Excel file.")}
				</p>
			)}
		</section>
	);
}
