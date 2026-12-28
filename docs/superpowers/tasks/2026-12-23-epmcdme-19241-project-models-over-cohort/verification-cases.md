# Verification scenarios — EPMCDME-19241

15 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-19241_TC_001 | Project chat offers and runs a listed model the cohort forbids | P1 | e2e_ui | AC1, AC5, AC2 |
| EPMCDME-19241_TC_002 | A listed router outside the cohort can be picked, survives a reload and runs | P1 | e2e_ui | AC6, AC12, AC29 |
| EPMCDME-19241_TC_003 | A cohort model missing from the project list falls back to a listed model | P1 | e2e_api | AC2, AC22 |
| EPMCDME-19241_TC_004 | A personal override replaces the project list | P1 | e2e_api | AC3, AC22 |
| EPMCDME-19241_TC_005 | Without a project list the cohort decides | P1 | e2e_api | AC4, AC22, AC23 |
| EPMCDME-19241_TC_006 | A project without access is held to the cohort and not refused | P1 | e2e_api | AC27 |
| EPMCDME-19241_TC_007 | A workflow runs on its project's models | P1 | e2e_api | AC9, AC12 |
| EPMCDME-19241_TC_008 | The proxy enforces the project's list for a limited caller | P1 | e2e_api | AC15, AC16, AC17 |
| EPMCDME-19241_TC_009 | The proxy's model listing matches what chat accepts | P1 | e2e_api | AC18 |
| EPMCDME-19241_TC_010 | The model check never changes who pays | P1 | e2e_api | AC25, AC26 |
| EPMCDME-19241_TC_011 | A member without a cohort sees no change | P1 | e2e_api | AC19 |
| EPMCDME-19241_TC_012 | Assistant form limits follow the project's list | P2 | e2e_ui | AC30 |
| EPMCDME-19241_TC_013 | Leaving the new workflow page after a refresh keeps the model list | P2 | e2e_ui |  |
| EPMCDME-19241_TC_014 | Creating an assistant accepts and refuses models by the project's list | P2 | e2e_api | AC10, AC22 |
| EPMCDME-19241_TC_015 | The form of a global assistant offers only models a run keeps | P2 | e2e_ui | AC5, AC30 |

### EPMCDME-19241_TC_001 — Project chat offers and runs a listed model the cohort forbids

**Preconditions**

- a cohort-limited member whose cohort allows only GPT-4.1 mini and GPT-5 nano
- a project whose own list holds GPT-4.1 (default) and the router SY Classifier GPT-5, both outside the cohort
- an assistant of that project configured with GPT-4.1

1. open the assistant page as the limited member → the page names GPT-4.1 and shows no notice that the model is unavailable or replaced
2. open a chat with the assistant and open the model selector → GPT-4.1 and the router are offered; GPT-4.1 mini and GPT-5 nano, which only the cohort allows, are not
3. send a message → the answer arrives, no substitution notice is shown, and the gateway log records GPT-4.1 for this user

- Verification: browser on the assistant and chat pages; model that ran read from the gateway's spend log
- Disposition: automate — run by verification

### EPMCDME-19241_TC_002 — A listed router outside the cohort can be picked, survives a reload and runs

**Preconditions**

- a cohort-limited member whose cohort allows only GPT-4.1 mini and GPT-5 nano
- a project whose own list holds GPT-4.1 (default) and the router SY Classifier GPT-5, both outside the cohort
- an assistant of that project

1. pick the router in the chat's model selector → the selector shows the router
2. reload the page → the router is still selected and no notice says it is unavailable
3. send a message → the answer arrives and the gateway log records the classifier and one of the router's own tier models for this user, not a cohort model as a replacement

- Verification: browser; models that ran read from the gateway's spend log
- Disposition: automate — run by verification

### EPMCDME-19241_TC_003 — A cohort model missing from the project list falls back to a listed model

**Preconditions**

- a cohort-limited member whose cohort allows only GPT-4.1 mini and GPT-5 nano
- a project whose own list holds GPT-4.1 (default) and the router SY Classifier GPT-5, both outside the cohort

1. read the model list of the project → GPT-4.1 mini and GPT-5 nano are absent; the default is GPT-4.1
2. send a chat message choosing GPT-4.1 mini → the run uses GPT-4.1 and the message names the project, not the cohort, as the cause

- Verification: model list and chat responses, spend log
- Disposition: automate — run by verification

### EPMCDME-19241_TC_004 — A personal override replaces the project list

**Preconditions**

- a cohort-limited member whose cohort allows only GPT-4.1 mini and GPT-5 nano
- a project listing GPT-4.1, with a personal override for the member holding only GPT-5 mini

1. read the model list of the project → only GPT-5 mini is offered and it is the default
2. run the project's assistant configured with GPT-4.1 → it runs on GPT-5 mini and the message names the personal model list
3. choose GPT-4.1 mini, which the cohort allows → it still runs on GPT-5 mini
4. open a chat of that project in the browser → the selector offers GPT-5 mini only

- Verification: model list and chat responses, spend log
- Disposition: automate — run by verification

### EPMCDME-19241_TC_005 — Without a project list the cohort decides

**Preconditions**

- a cohort-limited member whose cohort allows only GPT-4.1 mini and GPT-5 nano
- a project with no list and no override

1. read the model list of the project and the list without a project → both hold exactly GPT-4.1 mini and GPT-5 nano
2. run an assistant of the project configured with GPT-4.1 → it runs on an allowed cohort model and the message names the cohort
3. run it with GPT-5 nano → it runs on GPT-5 nano

- Verification: model list and chat responses, spend log
- Disposition: automate — run by verification

### EPMCDME-19241_TC_006 — A project without access is held to the cohort and not refused

**Preconditions**

- a cohort-limited member whose cohort allows only GPT-4.1 mini and GPT-5 nano
- a project listing GPT-4.1 that the member does not belong to

1. send an IDE virtual-assistant request naming that project and GPT-4.1 → the request answers 200 and runs on a model the cohort allows
2. send it with GPT-4.1 mini, which that project does not list → it runs on GPT-4.1 mini
3. read the model list for that project → 403

- Verification: HTTP status and spend log
- Disposition: automate — run by verification

### EPMCDME-19241_TC_007 — A workflow runs on its project's models

**Preconditions**

- a cohort-limited member whose cohort allows only GPT-4.1 mini and GPT-5 nano
- a project whose own list holds GPT-4.1 (default) and the router SY Classifier GPT-5, both outside the cohort
- a workflow of the project with nodes using inline assistants on GPT-4.1, GPT-4.1 mini and the router, and a node using a saved assistant of another project without a list

1. run the workflow as the limited member → it succeeds and no node ends with a model refusal
2. read the models that ran → the router node ran on a tier of the router and every other node on GPT-4.1, also the one whose saved assistant belongs to another project; no cohort model ran

- Verification: execution status, state outputs and spend log
- Disposition: automate — run by verification

### EPMCDME-19241_TC_008 — The proxy enforces the project's list for a limited caller

**Preconditions**

- a cohort-limited member whose cohort allows only GPT-4.1 mini and GPT-5 nano
- a project whose own list holds GPT-4.1 (default) and the router SY Classifier GPT-5, both outside the cohort

1. chat with the project header and GPT-4.1 → 200, served by GPT-4.1
2. chat with the project header and the listed router → 200, served by one of the router's tiers
3. chat with the project header and GPT-4.1 mini → switched to GPT-4.1, never GPT-4.1 mini
4. name GPT-4.1 mini in a URL path, which the proxy cannot rewrite → 403 naming the project
5. send a gzip body → 403
6. send GPT-4.1 with a fallback to GPT-4.1 mini → the fallback is not used
7. chat without the header and GPT-4.1 → switched to a cohort model

- Verification: HTTP status, serving model header, error detail
- Disposition: automate — run by verification

### EPMCDME-19241_TC_009 — The proxy's model listing matches what chat accepts

**Preconditions**

- a cohort-limited member whose cohort allows only GPT-4.1 mini and GPT-5 nano
- a project whose own list holds GPT-4.1 (default) and the router SY Classifier GPT-5, both outside the cohort
- the project has no funded budget, so the personal budget pays

1. list models with the project header → GPT-4.1 and the router, no other chat model
2. list models with the header of the project with an override → GPT-5 mini only
3. list models without the header → the cohort's two models
4. repeat with a funded project budget → the same models as before

- Verification: compare ids with the chat checks
- Disposition: automate — run by verification

### EPMCDME-19241_TC_010 — The model check never changes who pays

**Preconditions**

- a limited member and a member without a cohort in the same projects, one project with a funded budget and one without

1. send the same proxy request with the same model as both members, with and without the project header → payer kind, project and attribution fields in the spend log agree for both
2. run the same assistant on the web as both members → payer kind, project and attribution fields agree for both
3. run a workflow with an assistant of another project as both members → payer kind, project and attribution fields agree for both

- Verification: read-only queries on the gateway's spend log, comparing per-call fields
- Disposition: automate — run by verification

### EPMCDME-19241_TC_011 — A member without a cohort sees no change

**Preconditions**

- a member without a cohort in the same projects

1. read the model list of the project with a list → the project's list; without a project, the whole catalog
2. run the project's assistants with a listed and an unlisted model → the listed model runs; the unlisted one falls back to the project's default as before
3. chat through the proxy with the project header and a model off the list → forwarded unchanged: the proxy does not apply project lists to this member
4. send a gzip body through the proxy → not refused by the model check

- Verification: model list, chat and proxy responses, spend log
- Disposition: automate — run by verification

### EPMCDME-19241_TC_012 — Assistant form limits follow the project's list

**Preconditions**

- a cohort-limited member whose cohort allows only GPT-4.1 mini and GPT-5 nano
- a project whose own list holds GPT-4.1 (default) and the router SY Classifier GPT-5, both outside the cohort

1. open the form of an assistant of the project on a listed model outside the cohort → the effort and temperature fields match that model's features in the project's response
2. switch between the listed models → the fields follow the model
3. open the assistant form of a workflow node and switch between the listed models → the fields follow the model there too
4. type temperature 1.5 for a listed Claude model → the form says the maximum is 1; 0.7 is accepted

- Verification: browser on the assistant form compared with the project's model list response
- Disposition: automate — run by verification

### EPMCDME-19241_TC_013 — Leaving the new workflow page after a refresh keeps the model list

**Preconditions**

- a cohort-limited member whose cohort allows only GPT-4.1 mini and GPT-5 nano

1. open the new workflow page, refresh it, add an assistant node so the project's list is applied, then leave through the navigation → the models and routers offered without a project are the same as before, not empty and not the project's
2. repeat with the shared list arriving after the project's, and with the project's arriving after the page is left → same result

- Verification: browser; spec section Web UI (New Workflow page) and the caller's scenario 12
- Disposition: automate — run by verification

### EPMCDME-19241_TC_014 — Creating an assistant accepts and refuses models by the project's list

**Preconditions**

- a cohort-limited member whose cohort allows only GPT-4.1 mini and GPT-5 nano
- a project whose own list holds GPT-4.1 (default) and the router SY Classifier GPT-5, both outside the cohort

1. create an assistant of the project on GPT-4.1 → accepted
2. create one on GPT-4.1 mini, which only the cohort allows → refused, naming the project and not the cohort
3. create one on GPT-4.1 in the project without a list → refused, naming the cohort

- Verification: HTTP status and error detail
- Disposition: automate — run by verification

### EPMCDME-19241_TC_015 — The form of a global assistant offers only models a run keeps

**Preconditions**

- a cohort-limited member whose cohort allows only GPT-4.1 mini and GPT-5 nano
- a global assistant the member can edit, whose project lists models the cohort forbids

1. open the assistant's form and its model selector → only the cohort's models are offered, since the cohort decides for a global asset
2. pick a model → effort and temperature follow the list loaded without a project

- Verification: browser on the assistant form; the global flag is set in the intercepted response, so nothing is published
- Disposition: automate — run by verification

