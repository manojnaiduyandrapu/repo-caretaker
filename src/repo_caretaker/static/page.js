// Drafts contain strangers' text, so everything is set as text, never as HTML.
const $ = (id) => document.getElementById(id);
const say = (text) => { $("message").textContent = text; };

async function call(path, options = {}) {
  const headers = { Authorization: `Bearer ${sessionStorage.token}`, "Content-Type": "application/json" };
  const response = await fetch(path, { ...options, headers });
  if (response.status === 401) {
    sessionStorage.removeItem("token");
    $("login").hidden = false;
    $("drafts").replaceChildren();
    throw new Error("That token was not accepted.");
  }
  if (response.status === 409) throw new Error("That draft was already decided, or is out of date.");
  if (!response.ok) throw new Error(`Something went wrong (${response.status}).`);
  return response.json();
}

function card(draft) {
  const node = $("draft").content.cloneNode(true).firstElementChild;
  const text = node.querySelector("textarea");
  node.querySelector("h2").textContent = `${draft.repo}#${draft.issue_number}: ${draft.title}`;
  node.querySelector(".why").textContent = `${draft.purpose}: ${draft.reason}`;
  text.value = draft.draft;
  const original = text.value; // the browser may normalise line endings
  const decide = async (approve) => {
    const edited = approve && text.value !== original ? text.value : null;
    if (edited !== null && !edited.trim()) return say("The comment is empty.");
    node.querySelectorAll("button").forEach((b) => { b.disabled = true; });
    try {
      await call(`/approvals/${draft.id}`, { method: "POST", body: JSON.stringify({ approve, edited }) });
      say(approve ? "Approved. It will be posted shortly." : "Rejected.");
      node.remove();
    } catch (error) {
      say(error.message);
      node.querySelectorAll("button").forEach((b) => { b.disabled = false; });
    }
  };
  node.querySelector(".approve").onclick = () => decide(true);
  node.querySelector(".reject").onclick = () => decide(false);
  return node;
}

async function load() {
  try {
    const drafts = await call("/approvals");
    $("login").hidden = true;
    $("drafts").replaceChildren(...drafts.map(card));
    say(drafts.length ? "" : "Nothing is waiting for you.");
  } catch (error) {
    say(error.message);
  }
}

$("login").onsubmit = (event) => {
  event.preventDefault();
  sessionStorage.token = $("token").value;
  $("token").value = "";
  load();
};
if (sessionStorage.token) load();
