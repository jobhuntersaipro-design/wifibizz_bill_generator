const normalize = (s: string) => s.replace(/\s+/g, " ").trim().toUpperCase();

/**
 * The agent line for the sidebar: who owns this account.
 *
 * An upline account also crawls the cases of its downline agents. Thus the most
 * common agent in the cases can be a different person.
 *
 * `caseAgents` holds the account's distinct case agents, as "NAME (STAFF ID)".
 */
export function accountAgentLabel(accountName: string | null | undefined, caseAgents: string[]): string | null {
  const name = accountName?.trim() ?? "";

  // Some accounts have the login email as their name. That does not identify an agent.
  if (!name || name.includes("@")) return caseAgents.length === 1 ? caseAgents[0] : null;

  const wanted = normalize(name);
  const own = caseAgents.filter((agent) => {
    const parts = agent.match(/^(.*)\(([^()]*)\)\s*$/);
    return parts
      ? normalize(parts[1]) === wanted || normalize(parts[2]) === wanted
      : normalize(agent) === wanted;
  });
  return own.length === 1 ? own[0] : name;
}
