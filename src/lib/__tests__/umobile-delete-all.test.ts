import { beforeEach, describe, expect, it, vi } from "vitest";

const session = vi.fn();
const findMany = vi.fn();
const deleteMany = vi.fn();
const deleteFromR2 = vi.fn();

vi.mock("@/lib/admin-auth", () => ({ verifyAdminSession: () => session() }));
vi.mock("@/lib/r2", () => ({
  deleteFromR2: (key: string) => deleteFromR2(key),
  uploadToR2: vi.fn(),
}));
vi.mock("@/lib/prisma", () => ({
  prisma: {
    umobileModemImage: {
      findMany: (args: unknown) => findMany(args),
      deleteMany: (args: unknown) => deleteMany(args),
    },
  },
}));

import { adminDeleteAllUmobileImages } from "@/actions/umobile-images";

beforeEach(() => {
  vi.resetAllMocks();
  vi.spyOn(console, "error").mockImplementation(() => undefined);
  session.mockResolvedValue(true);
  findMany.mockResolvedValue([
    { id: "a", r2Key: "umobile-modems/a.jpg" },
    { id: "b", r2Key: "umobile-modems/pending-b" },
  ]);
  deleteMany.mockResolvedValue({ count: 2 });
});

describe("adminDeleteAllUmobileImages", () => {
  it("refuses a caller without an admin session", async () => {
    session.mockResolvedValue(false);
    expect(await adminDeleteAllUmobileImages(["a"])).toEqual({ success: false, error: "Unauthorized" });
    expect(findMany).not.toHaveBeenCalled();
    expect(deleteMany).not.toHaveBeenCalled();
  });

  it("refuses an empty or malformed list, so it never deletes without ids", async () => {
    for (const bad of [[], [""], undefined, [{ not: "x" }]]) {
      expect((await adminDeleteAllUmobileImages(bad as string[])).success).toBe(false);
    }
    expect(deleteMany).not.toHaveBeenCalled();
  });

  it("deletes only the confirmed ids and their stored files", async () => {
    expect(await adminDeleteAllUmobileImages(["a", "b"])).toEqual({ success: true, deleted: 2 });
    expect(deleteFromR2.mock.calls).toEqual([["umobile-modems/a.jpg"]]);
    expect(deleteMany).toHaveBeenCalledWith({ where: { id: { in: ["a", "b"] } } });
  });

  it("still deletes the rows when R2 refuses a file", async () => {
    deleteFromR2.mockRejectedValue(new Error("R2 down"));
    expect(await adminDeleteAllUmobileImages(["a", "b"])).toEqual({ success: true, deleted: 2 });
  });

  it("reports a database failure", async () => {
    deleteMany.mockRejectedValue(new Error("db down"));
    expect((await adminDeleteAllUmobileImages(["a"])).success).toBe(false);
  });
});
