import { expect, test, type Page } from "@playwright/test";

const now = new Date().toISOString();
const later = new Date(Date.now() + 60 * 60_000).toISOString();

const hospitalBoard = {
  generatedAt: now,
  operationalDate: now.slice(0, 10),
  boardVersion: "11.0",
  premises: { premisesRef: "bvs-bristol", name: "Bristol Referral Hospital" },
  areas: [
    { areaRef: "theatre-1", name: "Theatre 1", areaType: "theatre", department: "Surgery", capacity: 1, turnoverMinutes: 20 },
    { areaRef: "mri-1", name: "MRI", areaType: "imaging", department: "Diagnostic imaging", capacity: 1, turnoverMinutes: 15 },
  ],
  blocks: [
    { blockRef: "block-1", episodeRef: "EP-1001", patientRef: "P-1001", patientName: "Mabel", procedureName: "MRI spine", blockType: "diagnostic", areaRef: "mri-1", areaName: "MRI", startsAt: now, endsAt: later, status: "planned", riskLevel: "green", priority: 50, leadStaffRef: "staff-1", leadStaffName: "A. Nurse", leadStaffRole: "nurse", assistantRefs: [], equipmentRefs: [], requiredSkills: [], blockers: [], gates: {}, version: 1 },
    { blockRef: "block-2", episodeRef: "EP-1002", patientRef: "P-1002", patientName: "Oscar", procedureName: "Surgical review", blockType: "procedure", areaRef: "theatre-1", areaName: "Theatre 1", startsAt: later, endsAt: new Date(Date.now() + 2 * 60 * 60_000).toISOString(), status: "planned", riskLevel: "amber", priority: 40, leadStaffRef: "staff-2", leadStaffName: "Dr Patel", leadStaffRole: "clinician", assistantRefs: [], equipmentRefs: [], requiredSkills: ["surgical"], blockers: [], gates: {}, version: 1 },
  ],
  episodes: [
    { episodeRef: "EP-1001", patientRef: "P-1001", patientName: "Mabel", phase: "diagnostics", urgency: "urgent", ownerRole: "clinician", currentAreaRef: "mri-1", nextAction: "MRI spine", status: "active", version: 1 },
    { episodeRef: "EP-1002", patientRef: "P-1002", patientName: "Oscar", phase: "pre_op", urgency: "routine", ownerRole: "nurse", currentAreaRef: "theatre-1", nextAction: "Prepare for theatre", status: "active", version: 1 },
    { episodeRef: "EP-1003", patientRef: "P-1003", patientName: "Luna", phase: "referral_received", urgency: "urgent", ownerRole: "reception", nextAction: "Clinical triage", status: "active", version: 1 },
  ],
  conflicts: [],
  summary: { blocks: 2, episodes: 3, redConflicts: 0, amberConflicts: 0, unassignedBlocks: 0, blockedBlocks: 0, lastChangeId: 1 },
  liveWindow: { from: now, to: later, blocks: [] },
};

const workspace = {
  generatedAt: now,
  summary: { activePatients: 3, scheduledPatients: 2, unscheduledPatients: 1, unlinkedTasks: 0 },
  patientFlow: [
    { episodeRef: "EP-1001", patientName: "Mabel", urgency: "urgent", phase: "diagnostics", ownerRole: "clinician", currentAreaRef: "mri-1", currentAreaName: "MRI", nextAction: "MRI spine", scheduled: true, attention: [], taskCount: 1, redTaskCount: 0, overdueTaskCount: 0, schedule: [hospitalBoard.blocks[0]] },
    { episodeRef: "EP-1003", patientName: "Luna", urgency: "urgent", phase: "referral_received", ownerRole: "reception", currentAreaRef: null, currentAreaName: null, nextAction: "Clinical triage", scheduled: false, attention: ["Triage owner required"], taskCount: 1, redTaskCount: 0, overdueTaskCount: 0, schedule: [] },
  ],
  tasks: [{ id: 1, title: "Clinical triage", description: "Review referral and assign clinical owner", urgency: "urgent", status: "new", ownerRole: "clinician", patientName: "Luna", episodeRef: "EP-1003", sectionName: "Referral", roomName: null, dueAt: later, overdue: false }],
  unlinkedTasks: [],
  conflicts: [],
};

const careBrief = {
  generatedAt: now, episodeRef: "EP-1001", patientName: "Mabel", patientRef: "P-1001", status: "active", urgency: "urgent", phase: "diagnostics", serviceLine: "neurology", recordedControlsReady: true,
  who: { accountableRole: "clinician", leadName: "Dr Patel", leadRole: "clinician" }, what: { currentPhase: "diagnostics", currentOrNextProcedure: "MRI spine", nextAction: "Complete MRI and review findings" }, where: { areaRef: "mri-1", areaName: "MRI" }, when: { startsAt: now, endsAt: later, nextDeadline: null },
  how: { gateGaps: [], blockers: [], openTaskCount: 1, criticalTaskCount: 0, openConflictCount: 0, attention: [] }, why: { urgency: "urgent", flags: [], conflicts: [] },
  schedule: [{ blockRef: "block-1", procedureName: "MRI spine", areaName: "MRI", startsAt: now, endsAt: later, status: "planned", riskLevel: "green", leadStaffName: "A. Nurse" }], tasks: [{ id: 7, title: "Review MRI findings", description: "Review images and confirm next clinical action", urgency: "urgent", status: "new", ownerRole: "clinician", area: "MRI", dueAt: later, overdue: false }],
  links: { patientCommand: "/workspace", hospitalBoard: "/hospital-board", episodeCommand: "/episode-command?episode=EP-1001", patientRecord: "/patient-record?episode=EP-1001", clinicalExecution: "/clinical-execution?episode=EP-1001" }, clinicalBoundary: "Clinical decisions remain with the responsible clinician.",
};

async function mockHospitalApi(page: Page) {
  await page.route("**/api/**", async route => {
    const url = new URL(route.request().url());
    const pathname = url.pathname.replace(/^\/_lucyworks_api/, "");
    if (pathname === "/api/auth/me") return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ user: { id: "ui-test", subject: "ui-test", name: "Alex Morgan", role: "ops_manager", verified: true } }) });
    if (pathname === "/api/v26/context") return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ context: { organisationRef: "bvs", siteRef: "bvs-bristol", premisesRef: "bvs-bristol", version: 1 }, sites: [{ organisationRef: "bvs", siteRef: "bvs-bristol", premisesRef: "bvs-bristol", name: "Bristol Referral Hospital", role: "ops_manager", isPrimary: true }] }) });
    if (pathname === "/api/v11/master-board/day") return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(hospitalBoard) });
    if (pathname === "/api/v9/episodes/EP-1001/command-view") return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ episode: hospitalBoard.episodes[0], nextTransitions: {} }) });
    if (pathname === "/api/v14/operational-workspace") return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(workspace) });
    if (pathname === "/api/v16/care-brief/EP-1001") return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(careBrief) });
    if (pathname === "/api/day-control/blocks") return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ blocks: [] }) });
    if (["/api/v9/referrals", "/api/v12/identity-intakes", "/api/v12/triage"].includes(pathname)) return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ items: [] }) });
    return route.fulfill({ status: 200, contentType: "application/json", body: "{}" });
  });
}

async function assertProfessionalSurface(page: Page, path: string, expectedHeading: RegExp, screenshotName: string) {
  // The board polls continuously. Assert readiness using the visible heading below.
  await page.goto(path, { waitUntil: path === "/hospital-board" ? "domcontentloaded" : "networkidle" });
  await expect(page.getByRole("heading", { name: expectedHeading }).first()).toBeVisible();
  const bodyText = (await page.locator("body").innerText()).toLowerCase();
  for (const forbidden of ["prototype", "synthetic referral", "patient command v16", "guided referral intake v31", "care brief v16", "automation v23"]) expect(bodyText).not.toContain(forbidden);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(2);
  await page.screenshot({ path: `test-results/screenshots/${screenshotName}.png`, fullPage: true });
}

for (const viewport of [{ name: "desktop", width: 1440, height: 1000 }, { name: "tablet", width: 900, height: 1100 }, { name: "phone", width: 390, height: 844 }]) {
  test.describe(viewport.name, () => {
    test.use({ viewport: { width: viewport.width, height: viewport.height } });
    test.beforeEach(async ({ page }) => { await mockHospitalApi(page); });

    test("hospital operations opens on a dense command centre and preserves schedule actions", async ({ page }) => {
      await assertProfessionalSurface(page, "/hospital-board", /Hospital operations/i, `hospital-${viewport.name}`);
      await expect(page.getByRole("heading", { name: "Bristol Referral Hospital" })).toBeVisible();
      await expect(page.getByText("Theatre 1", { exact: true })).toBeVisible();
      await expect(page.getByText("MRI", { exact: true }).first()).toBeVisible();
      await page.getByRole("button", { name: /Mabel/i }).click();
      await expect(page.getByRole("link", { name: "Patient record" })).toHaveAttribute("href", "/patient-record?episode=EP-1001");
      await page.getByRole("button", { name: "Schedule control" }).click();
      await expect(page.getByRole("heading", { name: "15-minute operating grid" })).toBeVisible();
      await page.locator('[data-block-ref="block-1"]').click();
      await expect(page.getByRole("heading", { name: "Recorded gates" })).toBeVisible();
      await expect(page.getByRole("button", { name: "−15 min" })).toBeVisible();
      await expect(page.getByRole("button", { name: "Save assignment" })).toBeVisible();
      await expect(page.getByRole("button", { name: "Preview consequences" })).toBeVisible();
    });

    test("referral intake renders as a staff workflow", async ({ page }) => {
      await assertProfessionalSurface(page, "/referral-intake", /Referral intake/i, `referral-${viewport.name}`);
      await page.locator(".ri-steps button").nth(1).click();
      await expect(page.getByRole("heading", { name: "Owner & authority" })).toBeVisible();
    });

    test("patient workspace renders care-first", async ({ page }) => {
      await assertProfessionalSurface(page, "/workspace", /Patient workspace/i, `workspace-${viewport.name}`);
      await expect(page.getByText("Mabel").first()).toBeVisible();
      await expect(page.getByText("Critical attention")).toBeVisible();
    });

    test("care brief stays consistent with the professional shell", async ({ page }) => {
      await assertProfessionalSurface(page, "/care?episode=EP-1001", /Care brief/i, `care-${viewport.name}`);
      await expect(page.getByRole("heading", { name: "Mabel" })).toBeVisible();
      await expect(page.getByText("Controls clear")).toBeVisible();
    });
  });
}

test("schedule overrun preview never applies a delay", async ({ page }) => {
  await mockHospitalApi(page);
  const writes: string[] = [];
  page.on("request", request => {
    if ((request.method() !== "GET" && request.url().includes("/master-board/")) ||
        request.url().includes("/hospital-ops/blocks/")) writes.push(request.url());
  });
  await page.route("**/api/v11/master-board/day?**", route => route.fulfill({
    json: { ...hospitalBoard, liveWindow: { ...hospitalBoard.liveWindow, blocks: hospitalBoard.blocks } },
  }));
  const baseline = { changes: [], startDelayMinutes: 0, issues: [] };
  await page.route("**/api/v11/master-board/simulate", route => {
    expect(route.request().postDataJSON()).toMatchObject({
      blockRef: "block-1", expectedVersion: 1, overrunMinutes: 45,
    });
    return route.fulfill({ json: { readOnly: true, blockCount: 2, baseline, notes: [],
      linked: baseline, roomOrder: { ...baseline, startDelayMinutes: 15 } } });
  });
  await page.goto("/hospital-board");
  await page.getByRole("button", {name: "Schedule control"}).click();
  await page.locator(".liveStrip button").filter({hasText: "Mabel"}).click();
  const form = page.getByRole("region", {name: "Overrun simulation"});
  await form.getByLabel("Extra minutes").fill("0");
  await expect(form.getByRole("button", {name: "Compare impact"})).toBeDisabled();
  await form.getByLabel("Extra minutes").fill("45");
  await form.getByRole("button", {name: "Compare impact"}).click();
  await expect(form.getByText(/15 min total start delay/)).toBeVisible();
  await form.getByRole("button", {name: "Clear comparison"}).click();
  await expect(form.getByText(/15 min total start delay/)).toHaveCount(0);
  expect(writes).toHaveLength(1);
  expect(writes[0]).toContain("/simulate");
});

test("combine disruptions, review a ranked plan and clear stale results on edit", async ({ page }) => {
  await mockHospitalApi(page);
  await page.route("**/api/v11/master-board/day?**", route => route.fulfill({
    json: { ...hospitalBoard, liveWindow: { ...hospitalBoard.liveWindow, blocks: hospitalBoard.blocks } },
  }));
  const posts: string[] = [];
  page.on("request", req => {
    if (req.method()==="POST" && /master-board|hospital-ops/.test(req.url())) posts.push(req.url());
  });
  await page.route("**/api/v11/master-board/recovery-options", route => {
    const body = route.request().postDataJSON();
    expect(body.versions).toEqual({"block-1":1, "block-2":1});
    expect(body.incidents[0]).toMatchObject({kind:"overrun", minutes:45, blockRef:"block-1"});
    expect(body.incidents[1]).toMatchObject({kind:"absence", resourceRef:"staff-2", blockRef:"block-2"});
    return route.fulfill({ json: {readOnly:true, incidentCount:2, blockCount:2, examined:3, limited:false,
      plans:body.incidents[1].minutes===45 ? [{priorityDelay:750, totalDelay:15, reassignments:1, changes:[]}] : [],
      reasons:body.incidents[1].minutes===45 ? [] : ["No verified cover"]} });
  });
  await page.goto("/hospital-board");
  await page.getByRole("button",{name:"Schedule control"}).click();
  await page.locator(".liveStrip button").filter({hasText:"Mabel"}).click();
  const form = page.locator(".recoveryOptions");
  await form.getByText("Compare multiple disruptions").click();
  await form.getByRole("button",{name:"Add disruption"}).click();
  await form.getByLabel("Disruption 2").selectOption("absence");
  await form.getByLabel("Reference block 2").selectOption("block-2");
  await form.getByRole("button",{name:"Find plans"}).click();
  await expect(form.locator("summary").filter({hasText:"Best found · 15 min"})).toBeVisible();
  await form.getByLabel("Duration (min)", {exact:true}).fill("60");
  await expect(form.getByText(/Best found/)).toHaveCount(0);
  await form.getByRole("button",{name:"Find plans"}).click();
  await expect(form.getByText("No verified cover")).toBeVisible();
  await form.getByRole("button",{name:"Remove 2"}).click();
  await expect(form.getByText("No verified cover")).toHaveCount(0);
  expect(posts).toHaveLength(2);
  expect(posts.every(url=>url.endsWith("/recovery-options"))).toBe(true);
});

test("forecast a dated board and invalidate results on assumption edits", async ({page})=>{
  await mockHospitalApi(page);
  const posts:string[]=[];
  page.on("request",req=>{ if(req.method()==="POST" && /master-board|hospital-ops/.test(req.url())) posts.push(req.url()); });
  await page.route("**/api/v11/master-board/day?**",route=>route.fulfill({
    json:{...hospitalBoard, operationalDate:new URL(route.request().url()).searchParams.get("operational_date")},
  }));
  await page.route("**/api/v11/master-board/forecast",route=>{
    expect(route.request().postDataJSON()).toMatchObject({trials:2000,versions:{"block-1":1,"block-2":1}});
    return route.fulfill({json:{
      readOnly:true,assumptionBased:true,timezone:"Europe/London",notes:[],recordedChecks:{},
      baseline:{delayMinutes:0,lateBlocks:0,finish:later},dayRiskPct:{lateStart:40,lateFinish:3,shiftGap:5,protectedAtRisk:1},
      medianFinish:later,p90Finish:later,meanDelay:20,p90Delay:45,blocks:[],
      windows:[{area:"MRI",areaRef:"mri-1",hour:"11:00 GMT",riskPct:40,shiftGapPct:5,driver:"staff"}],
    }});
  });
  await page.goto("/hospital-board");
  await page.getByRole("button",{name:"Schedule control"}).click();
  const view=page.locator(".dayForecast");
  await view.getByText(/Forecast pressure/).click();
  await view.getByRole("button",{name:"Run 2,000 days"}).click();
  await expect(view.getByText("MRI · 11:00 GMT")).toBeVisible();
  await view.getByText("Adjust assumptions").click();
  await view.getByLabel(/Simulated days/).fill("0");
  await expect(view.getByText("MRI · 11:00 GMT")).toHaveCount(0);
  await expect(view.getByRole("button",{name:"Run 0 days"})).toBeDisabled();
  expect(posts).toHaveLength(1);
  expect(posts[0]).toContain("/forecast");
});
