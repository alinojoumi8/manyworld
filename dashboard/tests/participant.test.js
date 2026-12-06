import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  appendParticipantHistory,
  buildParticipantAction,
  initialParticipantValues,
  participantActionKey,
} from "../src/participant.js";

test("participant form preserves typed select values and variants", () => {
  const descriptor = {
    type: "apply_loan",
    variant: "firm",
    fields: [
      { name: "firm_id", kind: "hidden", default: 7 },
      { name: "bank_id", kind: "select", options: [{ value: 2, label: "Bank 2" }] },
      { name: "amount", kind: "number", default: 30000 },
    ],
  };

  const initial = initialParticipantValues(descriptor, null);
  assert.deepEqual(initial, { firm_id: 7, bank_id: 2, amount: 30000 });
  assert.equal(participantActionKey(descriptor), "apply_loan:firm");
  assert.deepEqual(buildParticipantAction(descriptor, {
    firm_id: 999,
    bank_id: 2,
    amount: "45000",
  }), {
    type: "apply_loan",
    variant: "firm",
    firm_id: 7,
    bank_id: 2,
    amount: 45000,
  });
});

test("participant history appends cursor pages without duplicate actions", () => {
  const current = { items: [{ id: 3 }, { id: 2 }], next_before_id: 2 };
  const page = { items: [{ id: 2 }, { id: 1 }], next_before_id: null };

  assert.deepEqual(appendParticipantHistory(current, page), {
    items: [{ id: 3 }, { id: 2 }, { id: 1 }],
    next_before_id: null,
  });
});

test("participant form reads and builds nested business ideas", () => {
  const descriptor = {
    type: "found_company",
    fields: [
      { name: "name", kind: "text", default: "New Firm" },
      { name: "mission", kind: "text", action_path: ["business_idea", "mission"] },
      { name: "offering", kind: "text", action_path: ["business_idea", "offering"] },
    ],
  };
  const queued = {
    type: "found_company",
    name: "Queued Firm",
    business_idea: { mission: "Serve neighbors", offering: "Local goods" },
  };

  assert.deepEqual(initialParticipantValues(descriptor, queued), {
    name: "Queued Firm",
    mission: "Serve neighbors",
    offering: "Local goods",
  });
  assert.deepEqual(buildParticipantAction(descriptor, {
    name: "New Firm",
    mission: "Build useful things",
    offering: "Useful goods",
  }), {
    type: "found_company",
    name: "New Firm",
    business_idea: {
      mission: "Build useful things",
      offering: "Useful goods",
    },
  });
});

test("participant form state survives catalog polls and resets only when the action changes", () => {
  const source = readFileSync(
    new URL("../src/components/ParticipantPanel.jsx", import.meta.url), "utf8",
  );
  // `catalog` is a fresh array every poll, so the memoised descriptor is a new
  // object every 10 s; the reset effect must key on the action's identity.
  assert.match(source, /const descriptorKey = descriptor \? participantActionKey\(descriptor\) : "";/);
  assert.match(source, /\}, \[descriptorKey, participant\?\.queued_action\?\.id\]\);/);
  assert.doesNotMatch(source, /\}, \[descriptor, participant\?\.queued_action\?\.id\]\);/);
});

test("optional rental price is omitted when blank and preserved when entered", () => {
  const descriptor = { type: "specify_construction_materials", variant: "construction-rental",
    fields: [{ name: "project_id", kind: "hidden", default: 7 },
      { name: "daily_rent_cents", kind: "number", required: false, default: "", min: 1 }] };
  const initial = initialParticipantValues(descriptor, null);
  assert.deepEqual(buildParticipantAction(descriptor, initial), { type: descriptor.type, variant: descriptor.variant, project_id: 7 });
  assert.deepEqual(buildParticipantAction(descriptor, { ...initial, daily_rent_cents: "300" }),
    { type: descriptor.type, variant: descriptor.variant, project_id: 7, daily_rent_cents: 300 });
});
