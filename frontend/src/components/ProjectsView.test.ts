/**
 * Projects card forge selector (node env, no jsdom): static markup for the
 * labels, the exported handlers for the PATCH payload and the 400 message.
 */
import { afterEach, describe, expect, it, vi } from "vitest";

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { api } from "@/api";
import { ProjectCard, changeForge, commitPostMerge, resumeLanding } from "@/components/ProjectsView";
import type { PostMergeRun, Project } from "@/types";

vi.mock("@/utils/softDing", () => ({ playReviewDing: vi.fn() }));

const project = (over: Partial<Project>): Project =>
  ({
    id: "p1",
    name: "p",
    root: "/tmp/p",
    extra_paths: [],
    verify_command: null,
    enabled: true,
    executor: "internal",
    delivery: "push",
    pr_api_base: null,
    pr_web_base: null,
    pr_repo: null,
    pr_base_branch: null,
    pr_token_file: null,
    ...over,
  }) as Project;

const render = (p: Project) => renderToStaticMarkup(createElement(ProjectCard, { project: p }));

afterEach(() => vi.unstubAllGlobals());

describe("ProjectCard forge", () => {
  it("shows Azure DevOps labels", () => {
    const html = render(project({ forge: "azure_devops" }));
    expect(html).toContain("Organization URL");
    expect(html).toContain("Project/Repository");
  });

  it("shows Gitea when forge is unset", () => {
    const html = render(project({}));
    expect(html).toContain('<option value="gitea" selected="">Gitea</option>');
    expect(html).toContain("api base");
    expect(html).toContain("owner/name");
    expect(html).not.toContain("Organization URL");
  });

  it("sends forge in the PATCH body", async () => {
    const calls: { url: string; init?: RequestInit }[] = [];
    vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
      calls.push({ url, init });
      return { ok: true, status: 200, json: async () => ({}) } as unknown as Response;
    });
    const errors: (string | null)[] = [];
    await changeForge(api.patchProject, project({}), "azure_devops", { pr_repo: "P/R" }, (m) => errors.push(m));
    expect(calls[0].init?.method).toBe("PATCH");
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({ forge: "azure_devops", pr_repo: "P/R" });
    expect(errors).toEqual([null]);
  });

  it("sends forge github", async () => {
    const calls: { url: string; init?: RequestInit }[] = [];
    vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
      calls.push({ url, init });
      return { ok: true, status: 200, json: async () => ({}) } as unknown as Response;
    });
    await changeForge(api.patchProject, project({}), "github", {}, () => {});
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({ forge: "github" });
  });

  it("sends forge bitbucket", async () => {
    const calls: { url: string; init?: RequestInit }[] = [];
    vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
      calls.push({ url, init });
      return { ok: true, status: 200, json: async () => ({}) } as unknown as Response;
    });
    await changeForge(api.patchProject, project({}), "bitbucket", {}, () => {});
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({ forge: "bitbucket" });
  });

  it("surfaces a 400 detail unchanged", async () => {
    const detail = "forge azure_devops requires pr_repo to be set";
    vi.stubGlobal("fetch", async () =>
      ({ ok: false, status: 400, statusText: "Bad Request", json: async () => ({ detail }) }) as unknown as Response,
    );
    const errors: (string | null)[] = [];
    await changeForge(api.patchProject, project({}), "azure_devops", {}, (m) => errors.push(m));
    expect(errors).toEqual([detail]);
  });
});

describe("ProjectCard post-merge", () => {
  const stubFetch = () => {
    const calls: { url: string; init?: RequestInit }[] = [];
    vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
      calls.push({ url, init });
      return { ok: true, status: 200, json: async () => ({}) } as unknown as Response;
    });
    return calls;
  };
  const sent = (calls: { init?: RequestInit }[]) => JSON.parse(String(calls[0].init?.body));

  it("renders the stored command and on-red option", () => {
    const html = render(project({ post_merge_command: "make smoke", post_merge_on_red: "pause_landing" }));
    expect(html).toContain('value="make smoke"');
    expect(html).toContain('<option value="pause_landing" selected="">pause_landing</option>');
  });

  it("shows the inactive hint only with the train on and a command set", () => {
    const hint = "inactive: merge train is on";
    const on = { merge_train: true, post_merge_command: "make smoke", post_merge_active: false };
    expect(render(project(on))).toContain(hint);
    expect(render(project({ ...on, merge_train: false, post_merge_active: true }))).not.toContain(hint);
    expect(render(project({ merge_train: true, post_merge_command: null, post_merge_active: false }))).not.toContain(hint);
  });

  it("sends only the changed command, on-red value, or a clear", async () => {
    const calls = stubFetch();
    const errors: (string | null)[] = [];
    const set = (m: string | null) => errors.push(m);
    await commitPostMerge(api.patchProject, project({}), "make smoke", "alert", set);
    expect(sent(calls)).toEqual({ post_merge_command: "make smoke" });
    calls.length = 0;
    await commitPostMerge(api.patchProject, project({}), "", "pause_landing", set);
    expect(sent(calls)).toEqual({ post_merge_on_red: "pause_landing" });
    calls.length = 0;
    await commitPostMerge(api.patchProject, project({ post_merge_command: "make smoke" }), "", "alert", set);
    expect(sent(calls)).toEqual({ post_merge_command: "" });
  });

  it("makes no call when nothing changed", async () => {
    const calls = stubFetch();
    await commitPostMerge(api.patchProject, project({ post_merge_command: "x" }), "x", "alert", () => {});
    expect(calls).toEqual([]);
  });
});

describe("ProjectCard post-merge result and landing pause", () => {
  const run = (over: Partial<PostMergeRun>): PostMergeRun => ({
    head_sha: "abcdef0123456789",
    status: "red",
    exit_code: 1,
    started_at: "2026-11-28T10:00:00Z",
    finished_at: "2026-11-28T10:01:00Z",
    output_tail: "boom: failed",
    pending_stories: [],
    red_stories: [],
    ...over,
  });

  it("shows a red run with sha and the output tail", () => {
    const html = render(project({ post_merge: run({}) }));
    expect(html).toContain("red");
    expect(html).toContain("abcdef0");
    expect(html).not.toContain("abcdef01");
    expect(html).toContain("<details");
    expect(html).toContain("boom: failed");
  });

  it("shows a green run", () => {
    expect(render(project({ post_merge: run({ status: "green", output_tail: "" }) }))).toContain("green");
  });

  it("shows nothing for a null post_merge", () => {
    const html = render(project({ post_merge: null }));
    expect(html).not.toContain("Output tail");
    expect(html).not.toContain("abcdef0");
  });

  it("shows the paused banner with a disabled button", () => {
    const html = render(
      project({ landing_paused: true, landing_pause_reason: "smoke red", landing_pause_head: "1234567890" }),
    );
    expect(html).toContain("Landing paused");
    expect(html).toContain("smoke red");
    expect(html).toContain("Resume landing");
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*>Resume landing/);
  });

  it("shows no banner when not paused", () => {
    expect(render(project({ landing_paused: false }))).not.toContain("Landing paused");
  });

  it("posts the resume and refreshes", async () => {
    const calls: { url: string; init?: RequestInit }[] = [];
    vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
      calls.push({ url, init });
      return { ok: true, status: 200, json: async () => ({}) } as unknown as Response;
    });
    const refresh = vi.fn(async () => {});
    await resumeLanding(api.resumeLanding, "p1", " fixed ", refresh, () => {});
    expect(calls[0].url).toContain("/projects/p1/landing/resume");
    expect(calls[0].init?.method).toBe("POST");
    expect(JSON.parse(String(calls[0].init?.body))).toEqual({ by: "local", reason: "fixed" });
    expect(refresh).toHaveBeenCalledOnce();
  });

  it("surfaces a 409 detail", async () => {
    const detail = "landing is not paused";
    vi.stubGlobal("fetch", async () =>
      ({ ok: false, status: 409, statusText: "Conflict", json: async () => ({ detail }) }) as unknown as Response,
    );
    const errors: (string | null)[] = [];
    await resumeLanding(api.resumeLanding, "p1", "x", async () => {}, (m) => errors.push(m));
    expect(errors).toEqual([detail]);
  });
});

describe("ProjectCard verify command", () => {
  const line = "No verify command: the automatic code gate leaves every code story to a human.";

  it("shows the line only when verify_command_set is false", () => {
    expect(render(project({ verify_command_set: false }))).toContain(line);
    expect(render(project({ verify_command_set: true }))).not.toContain(line);
    expect(render(project({}))).not.toContain(line);
  });
});
