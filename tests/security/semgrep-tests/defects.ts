// ruleid: frontend-consent-history-membership
const accepted = entry.acknowledgedSources.includes(source);
// ruleid: frontend-consent-history-membership
const current = older.acknowledgedSources.some(id => id === source);

// ok: frontend-consent-history-membership
const accepted = snapshot.currentConsentedSources.includes(source);



const tags = ['Questionnaires'];
// ruleid: test-array-self-membership
for (const tag of tags) { it(tag, () => { expect(tags).toContain(tag); }); }

// ok: test-array-self-membership
for (const status of statuses) { it(status, () => { expect(parseStatus(status)).toBe(status); }); }

