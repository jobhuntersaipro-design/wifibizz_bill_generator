import { describe, expect, it } from "vitest";
import { accountAgentLabel } from "../account-agent";

const DOWNLINES = ["LIN CHIN LEONG (ACE323)", "CHANG MING YONG (ACE264)"];

describe("accountAgentLabel", () => {
  it("shows the account name, not a downline agent", () => {
    expect(accountAgentLabel("ACE 3 ADVANCE SDN BHD", DOWNLINES)).toBe("ACE 3 ADVANCE SDN BHD");
    expect(accountAgentLabel("ACE 3 ADVANCE SDN BHD", DOWNLINES.slice(0, 1))).toBe("ACE 3 ADVANCE SDN BHD");
  });

  it("adds the staff ID when the account has cases of its own", () => {
    const agents = [...DOWNLINES, "ACE 3 ADVANCE SDN BHD (ACE000)"];
    expect(accountAgentLabel("Ace 3 Advance  Sdn Bhd", agents)).toBe("ACE 3 ADVANCE SDN BHD (ACE000)");
  });

  it("finds the agent when the account name is a staff ID", () => {
    expect(accountAgentLabel("PC013", ["CRYSTELLE GENERATE (PC013)"])).toBe("CRYSTELLE GENERATE (PC013)");
  });

  it("shows only the name when two agents have that name", () => {
    expect(accountAgentLabel("LOUIS", ["LOUIS (A1)", "LOUIS (A2)"])).toBe("LOUIS");
  });

  it("keeps a staff ID that the admin typed in the name", () => {
    expect(accountAgentLabel("ACE 3 ADVANCE SDN BHD (ACE000)", DOWNLINES)).toBe("ACE 3 ADVANCE SDN BHD (ACE000)");
  });

  it("uses the case agent for an email name only when there is one agent", () => {
    expect(accountAgentLabel("aiboot1@gmailcom", ["louis (AIB001)"])).toBe("louis (AIB001)");
    expect(accountAgentLabel("aiboot1@gmailcom", DOWNLINES)).toBeNull();
    expect(accountAgentLabel(null, [])).toBeNull();
  });
});
