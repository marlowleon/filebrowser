// Loaded on demand by administrators. Account data stays in the open dialog.
export function showUsers({ api, post, modal, button, el, glyph, chooseFolder }) {
  const panel = modal("Users", "usersPanel");
  panel.foot.remove();
  const search = searchField("Search users");
  const add = button("Add user", "plus", () => edit(), "primary");
  const reload = button("Refresh users", "refresh-cw", () => load(), "plain square", true);
  const toolbar = el("div", "userTools");
  toolbar.append(search.field, reload, add);
  const list = el("div", "userList");
  const notice = el("div", "userNotice");
  notice.setAttribute("role", "status");
  panel.content.append(toolbar, notice, list);
  let users = [], locations = [], canManageLocalAdmins = false;

  function allowedLocations(account) {
    return account?.oidc ? locations.filter((item) => !item.localOnly) : locations;
  }

  function allowedGrants(account) {
    if (!account.oidc) return account.grants;
    const restricted = new Set(locations.filter((item) => item.localOnly).map((item) => item.id));
    return account.grants.filter((grant) => !restricted.has(grant.location));
  }

  // A display name can be reused by another person. Never identify accounts by name.
  function openIDDetails(account) {
    const details = el("section", "openIDDetails");
    const heading = el("h3", "", "OpenID identity");
    heading.prepend(glyph("shield-check"));
    const values = el("dl");
    for (const [label, text] of [
      ["Display name", account.username],
      ["Issuer", account.oidc.issuer],
      ["Subject", account.oidc.subject],
    ]) {
      const value = el("dd");
      value.append(el("bdi", "", text));
      values.append(el("dt", "", label), value);
    }
    details.append(
      heading,
      values,
      el("small", "", "Display names can match. Verify the issuer and subject with your identity provider."),
    );
    return details;
  }

  function searchField(label) {
    const field = el("label", "search");
    const input = el("input");
    input.type = "search";
    input.autocomplete = "off";
    input.placeholder = label;
    input.setAttribute("aria-label", label);
    field.append(glyph("search"), input);
    return { field, input };
  }

  async function load(message = "") {
    add.disabled = reload.disabled = true;
    panel.error.textContent = "";
    notice.textContent = "Loading users…";
    users = [];
    list.replaceChildren();
    try {
      const data = await (await api("/api/admin/users")).json();
      if (!panel.dialog.open) return;
      users = data.users;
      locations = data.locations;
      canManageLocalAdmins = data.canManageLocalAdmins;
      if (message) search.input.value = "";
      notice.textContent = message;
      add.disabled = false;
      display();
    } catch (error) {
      notice.textContent = message;
      panel.error.textContent = error.message;
    } finally {
      reload.disabled = false;
    }
  }

  function display() {
    list.replaceChildren();
    const term = search.input.value.trim().toLowerCase();
    const matches = users.filter((u) =>
      [u.username, u.oidc ? "OpenID" : "Local", u.oidc?.issuer, u.oidc?.subject, u.admin ? "Administrator" : "User"].some(
        (value) => value?.toLowerCase().includes(term),
      ),
    );
    matches.sort((a, b) => a.username.localeCompare(b.username, undefined, { numeric: true }));
    for (const account of matches) {
      const { username, oidc, enabled } = account;
      const row = el("div", "userRow");
      row.setAttribute("role", "group");
      row.setAttribute("aria-label", oidc ? username + " · OpenID · " + oidc.subject : username);
      const details = el("div", "userDetails");
      const count = allowedGrants(account).length;
      const name = el("div", "userName");
      name.append(
        el("bdi", "ellipsis", username),
        el("span", oidc ? "userSource external" : "userSource", oidc ? "OpenID" : "Local"),
      );
      const meta = el("small", "userMeta");
      if (oidc) {
        const chars = [...oidc.subject];
        const short = chars.length > 14
          ? chars.slice(0, 5).join("") + "…" + chars.slice(-6).join("")
          : oidc.subject;
        const subject = el("bdi", "subjectPreview", short);
        subject.title = oidc.subject;
        meta.append(subject);
      }
      if (account.admin) {
        const role = el("span", "adminMark", "Administrator");
        role.prepend(glyph("shield-check"));
        meta.append(role);
      } else {
        meta.append(el("span", "", !count ? "No file access" : count === 1 ? "1 location" : count + " locations"));
      }
      details.append(name, meta);
      const actions = el("div", "userActions");
      const toggle = enabled ? "Disable" : "Enable";
      actions.append(button("Edit", "pencil", () => edit(account), ""));
      if (!oidc) actions.append(
        button("Reset password for " + username, "key-round", () => reset(account), "plain square", true),
      );
      actions.append(
        button(toggle + " " + username, enabled ? "lock-keyhole" : "check", () => confirm(account, toggle), "plain square", true),
        button("Delete " + username, "trash-2", () => confirm(account, "Delete"), "plain square remove", true),
      );
      row.append(
        el("span", "userAvatar", ([...username][0] || "?").toUpperCase()),
        details,
        el("span", enabled ? "userStatus enabled" : "userStatus", enabled ? "Enabled" : "Disabled"),
        actions,
      );
      list.append(row);
    }
    if (!matches.length) {
      const empty = el("div", "empty");
      const mark = el("span", "medallion");
      mark.append(glyph(users.length ? "search" : "users"));
      empty.append(
        mark,
        el("strong", "", users.length ? "No matching users" : "No users added yet"),
        el("span", "", users.length ? "Try a name, issuer or subject." : "Add a local user to share folders and network locations."),
      );
      list.append(empty);
    }
  }

  // The revision sent by the server is required for every account change.
  function fields(account) {
    const { id, revision, username, enabled, admin } = account;
    return { id, revision, username, enabled, admin, grants: allowedGrants(account) };
  }

  function submit(editor, label, payload, message, { danger = false, remove = false } = {}) {
    const { content, dialog, foot, error } = editor;
    const cancel = button("Cancel", "", () => dialog.close(), "");
    const close = dialog.querySelector(".row button");
    const save = button(label, "", async () => {
      if (save.disabled) return;
      error.textContent = "";
      try {
        const body = payload();
        if (!body) return;
        content.inert = save.disabled = cancel.disabled = close.disabled = true;
        await post(remove ? "admin/users/delete" : "admin/users", body);
        dialog.close();
        await load(message);
      } catch (err) {
        error.textContent = err.message;
      } finally {
        content.inert = save.disabled = cancel.disabled = close.disabled = false;
      }
    }, danger ? "danger" : "primary");
    foot.append(cancel, save);
    dialog.oncancel = (event) => {
      if (save.disabled) event.preventDefault();
    };
    dialog.onkeydown = (event) => {
      if (event.key === "Enter" && event.target.matches("input[type=text], input[type=password]")) {
        event.preventDefault();
        save.click();
      }
    };
    dialog.showModal();
    if (danger) cancel.focus();
    else content.querySelector("input:not([readonly])")?.focus();
  }

  function confirm(account, action) {
    const { id, revision, username, oidc } = account;
    const editor = modal(action + " user?", "userConfirm");
    if (oidc) editor.content.append(openIDDetails(account));
    const question = oidc ? {
      Delete: "Deleting removes this account and its assignments. The user can register again if registration is open. Disable the account to block future sign-ins.",
      Disable: "Sign this person out of Filebrowser and block sign-in here? Their OpenID account and saved permissions will stay intact.",
      Enable: "Allow this OpenID account to sign in again with its assigned access?",
    } : {
      Delete: "Delete “" + username + "” and remove their access? Their files will remain in place.",
      Disable: "Disable “" + username + "”? They won’t be able to sign in until you enable the account.",
      Enable: "Allow “" + username + "” to sign in with their assigned access?",
    };
    editor.content.append(el("p", "", question[action]));
    submit(
      editor, action,
      () => action === "Delete" ? { id, revision } : { ...fields(account), enabled: action === "Enable" },
      action === "Delete" ? "User deleted." : "Account status updated.",
      { danger: action !== "Enable", remove: action === "Delete" },
    );
  }

  function inputField(parent, label, type, name) {
    const wrapper = el("label", "", label);
    const input = el("input");
    Object.assign(input, { type, name, required: true, autocomplete: type === "password" ? "new-password" : "off" });
    wrapper.append(input);
    parent.append(wrapper);
    return input;
  }

  function passwords(editor) {
    const wrap = el("div", "userCredentials");
    const password = inputField(wrap, "Password", "password", "password");
    const repeat = inputField(wrap, "Confirm password", "password", "confirm");
    editor.content.append(wrap, el("small", "passHint", "Use 15 to 512 characters."));
    editor.dialog.addEventListener("close", () => {
      password.value = repeat.value = "";
    });
    return () => {
      if (Array.from(password.value.trim()).length < 15 || Array.from(password.value).length > 512) {
        password.focus();
        throw new Error("Passwords must have 15 to 512 characters.");
      }
      if (password.value !== repeat.value) {
        repeat.focus();
        throw new Error("The passwords don’t match.");
      }
      return password.value;
    };
  }

  function reset(account) {
    if (account.oidc) return;
    const editor = modal("Reset password", "userReset");
    editor.content.append(el("p", "", "Set a new password for “" + account.username + "”."));
    const password = passwords(editor);
    submit(editor, "Reset password", () => ({ ...fields(account), password: password() }), "Password reset.");
  }

  function edit(account) {
    const editor = modal(account ? "Edit user" : "Add local user", "userEditor");
    const { content } = editor;
    const identity = el("div", "userIdentity");
    let username;
    if (account?.oidc) {
      content.append(openIDDetails(account));
      identity.append(el("small", "", "Turning this off signs the user out and blocks access to Filebrowser. Their OpenID account stays active."));
    } else {
      username = inputField(identity, "Username", "text", "username");
      username.value = account?.username || "";
      username.readOnly = !!account;
      username.autocapitalize = "none";
      username.spellcheck = false;
      username.maxLength = 64;
    }
    const state = el("label", "userToggle");
    const enabled = el("input");
    enabled.type = "checkbox";
    enabled.name = "enabled";
    enabled.checked = account?.enabled ?? true;
    state.append(enabled, account?.oidc ? "Allow sign-in" : "Enabled");
    identity.append(state);
    content.append(identity);
    const password = account ? null : passwords(editor);
    const admin = el("input");
    admin.type = "checkbox";
    admin.name = "admin";
    admin.setAttribute("aria-label", "Administrator");
    admin.checked = !!account?.admin;
    const role = el("label", "adminChoice");
    const description = el("span");
    const title = el("strong", "", "Administrator");
    title.prepend(glyph("shield-check"));
    description.append(title, el("small", "", "Can manage users and other admins, access all local files and eligible shares, and edit wherever storage allows."));
    role.append(admin, description);
    role.hidden = !account?.oidc && !canManageLocalAdmins;
    const assignments = el("div");
    content.append(role, assignments);
    const saved = account ? allowedGrants(account) : [];
    const { all, summary } = permissions({ ...editor, content: assignments }, saved, allowedLocations(account));
    const adminNotice = el("small", "grantSummary", saved.length
      ? "Removing administrator rights will restore this user’s saved folder and share assignments."
      : "Removing administrator rights will leave this user without file access until you assign locations.");
    editor.foot.before(adminNotice);
    function showRole() {
      assignments.hidden = summary.hidden = admin.checked;
      adminNotice.hidden = !admin.checked;
    }
    admin.onchange = showRole;
    showRole();
    submit(editor, account ? "Save changes" : "Create user", () => {
      if (!account && !/^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$/.test(username.value)) {
        username.focus();
        throw new Error("Start with a letter or number. Use up to 64 letters, numbers, dots, underscores or hyphens.");
      }
      return {
        ...(account ? fields(account) : { username: username.value, password: password() }),
        enabled: enabled.checked,
        admin: admin.checked,
        grants: admin.checked ? saved : all(),
      };
    }, account ? "Changes saved." : "User added.");
  }

  function permissions({ content, foot }, grants, available) {
    const local = available.find((item) => item.id === "local");
    const folders = grants.filter((g) => g.location === "local").map((g) => ({ ...g }));
    const shares = available.filter((item) => item.id !== "local");
    const selected = new Map();
    for (const grant of grants) {
      if (grant.location === "local") continue;
      selected.set(grant.location, grant);
      if (!shares.some((item) => item.id === grant.location))
        shares.push({ id: grant.location, label: grant.location + " (unavailable)", writable: false, unavailable: true });
    }
    const summary = el("small", "grantSummary");
    summary.setAttribute("role", "status");
    const all = () => [...folders, ...selected.values()];
    function describe() {
      const count = folders.length + selected.size;
      summary.textContent = count
        ? (count === 1 ? "1 location" : count + " locations") + " selected. Edit access includes deleting files."
        : "No file access. Choose a folder or share to give this user access.";
    }

    function level(label, location, grant, change) {
      const select = el("select");
      select.setAttribute("aria-label", "Access to " + label);
      if (location !== local) select.add(new Option("No access", "none"));
      select.add(new Option("Read only", "read"));
      if (location?.writable) select.add(new Option("Read and edit", "edit"));
      else if (grant?.writable) {
        const stale = new Option("Edit unavailable", "edit");
        stale.disabled = true;
        select.add(stale);
      }
      select.value = !grant ? "none" : grant.writable ? "edit" : "read";
      select.onchange = () => {
        change(select.value);
        describe();
      };
      return select;
    }

    const folderList = el("div", "grantList");
    function drawFolders() {
      folderList.replaceChildren();
      for (const grant of folders) {
        const row = el("div", "grantRow");
        const remove = button("Remove " + grant.path, "x", () => {
          folders.splice(folders.indexOf(grant), 1);
          drawFolders();
        }, "plain square remove", true);
        row.append(
          glyph("folder"),
          el("bdi", "grantLabel", grant.path),
          level(grant.path, local, grant, (value) => (grant.writable = value === "edit")),
          remove,
        );
        folderList.append(row);
      }
      describe();
    }

    function conflict(path) {
      if (!path) return "Open a folder to select it. The entire local drive cannot be shared.";
      if (folders.some((g) => g.path === path || path.startsWith(g.path + "/") || g.path.startsWith(path + "/")))
        return "This folder overlaps another selection. Choose a different folder or remove that selection.";
      return "";
    }
    if (local || folders.length) {
      const heading = el("div", "grantHeading");
      heading.append(el("h3", "", "Local folders"));
      if (local) heading.append(button("Add folder", "folder-plus", async () => {
        const path = await chooseFolder("", local, conflict);
        if (!path || conflict(path)) return;
        folders.push({ location: "local", path, writable: false });
        drawFolders();
        folderList.lastElementChild.querySelector("select").focus();
      }, ""));
      content.append(heading, folderList);
      drawFolders();
    }
    if (shares.length) {
      const shareList = el("div", "grantList");
      const heading = el("div", "grantHeading");
      heading.append(el("h3", "", "Network shares"));
      const search = searchField("Find a share");
      if (shares.length > 5) heading.append(search.field);
      const bulk = el("div", "shareBulk");
      bulk.setAttribute("role", "group");
      bulk.setAttribute("aria-label", "Change access for all matching network shares");
      const count = el("small");
      count.setAttribute("role", "status");
      const selectAll = button("Select all", "check-check", () => apply("select"), "");
      const read = button("Read only", "", () => apply("read"), "");
      const edit = button("Read and edit", "", () => apply("edit"), "");
      const clear = button("Clear", "", () => apply("none"), "plain");
      selectAll.title = "Give read access to unselected matches and keep existing edit access";
      read.title = "Set all matching shares to read only";
      edit.title = "Allow edits on writable matches and reading on the rest";
      clear.title = "Remove access to all matching shares";
      bulk.append(selectAll, read, edit, clear, count);
      content.append(heading, bulk, shareList);

      // Only the current filter's available shares participate. Store individual
      // grants so newly configured shares never inherit a bulk selection.
      const visible = new Map();
      function updateBulk() {
        const matches = [...visible.keys()];
        const chosen = matches.filter((share) => selected.has(share.id)).length;
        const writable = matches.filter((share) => share.writable).length;
        const scope = search.input.value.trim() ? "Filtered · " : "";
        count.textContent = scope + chosen + " of " + matches.length + " selected · " + writable + " editable";
        selectAll.disabled = chosen === matches.length;
        read.disabled = !matches.length;
        edit.disabled = !writable;
        clear.disabled = !chosen;
      }

      function setAccess(share, value) {
        if (value === "none") selected.delete(share.id);
        else selected.set(share.id, { location: share.id, path: "", writable: value === "edit" });
      }

      function apply(action) {
        for (const [share, value] of bulkShareChanges(visible.keys(), selected, action)) {
          setAccess(share, value);
          visible.get(share).value = value;
        }
        updateBulk();
        describe();
      }

      function displayShares() {
        const term = search.input.value.trim().toLocaleLowerCase();
        shareList.replaceChildren();
        visible.clear();
        for (const share of shares) {
          if (!share.label.toLocaleLowerCase().includes(term)) continue;
          const row = el("div", "grantRow");
          const select = level(share.label, share, selected.get(share.id), (value) => {
            setAccess(share, value);
            updateBulk();
          });
          if (!share.unavailable) visible.set(share, select);
          row.append(glyph("network"), el("bdi", "grantLabel", share.label), select);
          shareList.append(row);
        }
        updateBulk();
        if (!shareList.childElementCount) shareList.append(el("small", "", "No matching shares."));
      }
      search.input.oninput = displayShares;
      displayShares();
    }
    describe();
    foot.before(summary);
    return { all, summary };
  }

  search.input.oninput = display;
  panel.dialog.showModal();
  search.input.focus();
  load();
}

// Return only the matching shares whose draft permissions should be set.
export function bulkShareChanges(matches, selected, action) {
  const changes = [];
  for (const share of matches) {
    if (share.id === "local" || share.unavailable) continue;
    if (action === "select" && selected.has(share.id)) continue;
    const value = action === "none" ? "none" : action === "edit" && share.writable ? "edit" : "read";
    changes.push([share, value]);
  }
  return changes;
}
