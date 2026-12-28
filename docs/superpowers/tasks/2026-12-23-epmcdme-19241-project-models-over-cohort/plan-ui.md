# Project Models Over Cohort: codemie-ui Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The web UI offers a project's routers and applies its model limits even when the list loaded without a project does not contain them (AC29, AC30).

**Architecture:** The store keeps a project's routers, with their tiers, next to its models. Readers that looked only in the list without a project look in the project's list first.

**Tech Stack:** React, TypeScript, valtio, Yup, vitest.

**Spec:** `spec.md` in this directory, section "Web UI". Repository: `codemie-ui`, a separate MR after the backend and released together with it.

## Global Constraints

- Paths are relative to the `codemie-ui` root. Read its agentic docs first. Do not run `npm install` when `node_modules` exists.
- Tests: `npx vitest run <files>`, one process at a time.
- No new comments except for a genuine edge case; update comments the change makes wrong.
- Commit per task as `EPMCDME-19241: <summary>`, ending with "Generated with AI" and `Co-Authored-By: codemie-ai <codemie.ai@gmail.com>`. Add files by explicit path.
- The data source form keeps the list without a project: indexing is decided by the cohort.

## Review Focus

1. The project list is still loading: limits come from the list without a project, and nothing is cleared (Task 2).
2. The project request fails: no routers left from an earlier response are offered (Task 1).
3. The user switches the assistant to another project or makes it global: limits follow (Task 2).

---

### Task 1: Project chats take routers from the project response

Test-first: yes - a project router missing from `llmRouters` is not offered in the chat.

**Files:**
- Modify: `src/store/appInfo.ts:114,557-588,632-637`
- Modify: `src/store/chats.ts:1544-1553`
- Modify: `src/pages/chat/hooks/usePremiumModelTip.ts:44-54`
- Modify: `src/pages/assistants/components/AssistantDetails/components/AssistantDetailsSidebarSections.tsx:206-215`
- Test: `src/store/__tests__/appInfo.projectLlmModels.node.test.ts`
- Test: `src/store/__tests__/chats.test.ts`
- Test: `src/pages/chat/hooks/__tests__/usePremiumModelTip.test.ts`
- Test: `src/pages/chat/components/ChatPrompt/__tests__/ChatPromptLlmSelector.projectModels.test.tsx`

**Interfaces:** Produces `appInfoStore.projectLlmRouters: Record<string, LLMRouterOption[]>`, filled by `fetchProjectLLMModels` with `mapLlmRouter` and cleared by `invalidateProjectLLMModels`; and `findLLMLabel(value: string, projectName?: string)`.

- [ ] **Step 1: Failing tests**
  - `fetchProjectLLMModels` stores the routers with `tiers`; `invalidateProjectLLMModels` clears both records.
  - `getModelsForCurrentChat` offers a project router absent from `llmRouters`, tiers included; a failed project request offers none.
  - The selector keeps a stored pick of such a router and shows no "not available" notice.
  - The premium tip recognises a premium project router; `findLLMLabel` returns the project's label, else the general one, else the value.
- [ ] **Step 2:** Run the four files. Expected: FAIL.
- [ ] **Step 3:** Implement. In `chats.ts` keep `routerIds` and filter `projectLlmRouters[projectId] ?? []` by it. The tip reads `filteredRouters` of `chatsStore` in a project chat, as it already does for models. The assistant page passes the assistant's project, or nothing for a global one, and loads that project's list when it is missing.
- [ ] **Step 4:** Run the four files. Expected: PASS. Commit.

---

### Task 2: Model limits come from the project's list

Test-first: yes - a listed model outside the list without a project gets no effort levels.

**Files:**
- Modify: `src/pages/assistants/hooks/useModelParamsFields.ts:29-47`
- Modify: `src/pages/assistants/utils/effortConstraints.ts:23-42`
- Modify: `src/pages/assistants/utils/temperatureConstraints.ts:66-106`
- Modify: `src/pages/assistants/components/AssistantForm/components/AssistantSetup/AssistantSetupSection.tsx:80-96`
- Modify: `src/pages/workflows/editor/configPanels/components/VirtualAssistantForm.tsx:130-159`
- Test: `src/pages/assistants/hooks/__tests__/useModelParamsFields.test.ts`
- Test: `src/pages/assistants/utils/__tests__/effortConstraints.node.test.ts`
- Test: `src/pages/assistants/utils/__tests__/temperatureConstraints.node.test.ts`
- Test: `src/pages/workflows/editor/configPanels/components/__tests__/VirtualAssistantForm.schema.node.test.ts`

**Interfaces:** Consumes `appInfoStore.projectLlmModels`. Produces the hook option `project?: string | null`. The models used are `projectLlmModels[project] ?? llmModels`, or `llmModels` without a project.

- [ ] **Step 1: Failing tests**
  - Hook: effort levels, temperature maximum and temperature support come from the project's entry; without a project, or while its list is missing, from `llmModels`; a changed `project` changes the result.
  - Validation rules: with `project: 'p'` a level the project's model does not offer is refused and one it offers accepted; with `is_global: true` the list without a project is used; the workflow schema reads the project from the Yup context `$modelProject`.
- [ ] **Step 2:** Run the four files. Expected: FAIL.
- [ ] **Step 3:** Implement. Both rules use `.when(['llm_model_type', 'project', 'is_global', '$modelProject'], ...)`: `$modelProject` first, else `project` unless `is_global`. `AssistantSetupSection` watches `project` and `is_global`, as `ModelSelectorField.tsx:36,58` does. `VirtualAssistantForm` passes `isGlobal ? undefined : project` to the hook and as `context: { modelProject }` to `useForm`. The selector in both forms already loads the project's list, so the hook fetches nothing.
- [ ] **Step 4:** Run the four files plus `VirtualAssistantForm.integration.test.tsx`. Expected: PASS. Commit.

---

### Task 3: New Workflow page restores the shared routers

Test-first: yes - after the page closes, `llmRouters` still holds the project's routers.

**Files:**
- Modify: `src/pages/workflows/NewWorkflowPage.tsx:134-161`
- Test: `src/pages/workflows/__tests__/NewWorkflowPage.test.tsx`

- [ ] **Step 1:** Failing test: with a project selected and then the page unmounted, `appInfoStore.llmModels` and `appInfoStore.llmRouters` both equal their values from before. Run the file. Expected: FAIL.
- [ ] **Step 2:** Save and restore `llmRouters` next to `llmModels`. A response arriving after cleanup must restore both too, because `getLLMModels` writes the shared lists before `cancelled` is checked. Run the file. Expected: PASS. Commit.
