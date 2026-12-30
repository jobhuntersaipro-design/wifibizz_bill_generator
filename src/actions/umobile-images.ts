"use server";

import { verifyAdminSession } from "@/lib/admin-auth";
import { prisma } from "@/lib/prisma";
import { deleteFromR2, uploadToR2 } from "@/lib/r2";
import { sniffImageMime, umobileImageFileError } from "@/lib/umobile-image-rules";

export type UmobileImageView = {
  id: string;
  filename: string;
  createdAt: string;
  previewUrl: string;
};

function previewUrl(id: string): string {
  return `/api/admin/umobile-images/${id}`;
}

export async function adminListUmobileImages(): Promise<{
  success: boolean;
  error?: string;
  images: UmobileImageView[];
}> {
  if (!(await verifyAdminSession())) {
    return { success: false, error: "Unauthorized", images: [] };
  }
  const rows = await prisma.umobileModemImage.findMany({
    orderBy: { createdAt: "desc" },
    select: { id: true, filename: true, createdAt: true },
  });
  return {
    success: true,
    images: rows.map((row) => ({
      id: row.id,
      filename: row.filename,
      createdAt: row.createdAt.toISOString(),
      previewUrl: previewUrl(row.id),
    })),
  };
}

export async function adminUploadUmobileImage(formData: FormData): Promise<{
  success: boolean;
  error?: string;
  image?: UmobileImageView;
}> {
  if (!(await verifyAdminSession())) {
    return { success: false, error: "Unauthorized" };
  }

  const file = formData.get("file");
  if (!(file instanceof File)) {
    return { success: false, error: "No file selected." };
  }
  const invalid = umobileImageFileError(file);
  if (invalid) return { success: false, error: invalid };

  const buf = Buffer.from(await file.arrayBuffer());
  // The stored type comes from the bytes: a renamed non-image would otherwise sit in the
  // pool and silently drop the modem page from every bill that picked it.
  const contentType = sniffImageMime(buf);
  if (!contentType) {
    return { success: false, error: "The file is not a readable PNG or JPEG image." };
  }
  const ext = contentType === "image/png" ? "png" : "jpg";
  const filename = file.name.replace(/[/\\]/g, "").slice(0, 200) || `modem.${ext}`;

  const row = await prisma.umobileModemImage.create({
    data: {
      filename,
      contentType,
      r2Key: `umobile-modems/pending-${crypto.randomUUID()}`,
    },
  });
  const r2Key = `umobile-modems/${row.id}.${ext}`;

  try {
    await uploadToR2(r2Key, buf, contentType);
    const saved = await prisma.umobileModemImage.update({
      where: { id: row.id },
      data: { r2Key },
      select: { id: true, filename: true, createdAt: true },
    });
    return {
      success: true,
      image: {
        id: saved.id,
        filename: saved.filename,
        createdAt: saved.createdAt.toISOString(),
        previewUrl: previewUrl(saved.id),
      },
    };
  } catch (error) {
    await deleteFromR2(r2Key).catch(() => undefined);
    await prisma.umobileModemImage.delete({ where: { id: row.id } }).catch(() => undefined);
    console.error(
      "adminUploadUmobileImage error:",
      error instanceof Error ? error.message : error,
    );
    return { success: false, error: "Upload failed. Try again." };
  }
}

export async function adminDeleteUmobileImage(id: string): Promise<{
  success: boolean;
  error?: string;
}> {
  if (!(await verifyAdminSession())) {
    return { success: false, error: "Unauthorized" };
  }
  if (!id) return { success: false, error: "Missing image." };

  const row = await prisma.umobileModemImage.findUnique({
    where: { id },
    select: { id: true, r2Key: true },
  });
  if (!row) return { success: true };

  try {
    if (!row.r2Key.includes("/pending-")) {
      await deleteFromR2(row.r2Key);
    }
  } catch (error) {
    console.error(
      "adminDeleteUmobileImage r2:",
      error instanceof Error ? error.message : error,
    );
  }

  await prisma.umobileModemImage.delete({ where: { id: row.id } });
  return { success: true };
}

/**
 * Deletes every image the admin confirmed, on all gallery pages.
 *
 * The caller sends the ids behind the count in the dialog. An image that another admin
 * adds after the page loaded is not in that count, so it stays.
 */
export async function adminDeleteAllUmobileImages(ids: string[]): Promise<{
  success: boolean;
  error?: string;
  deleted?: number;
}> {
  if (!(await verifyAdminSession())) {
    return { success: false, error: "Unauthorized" };
  }
  if (!Array.isArray(ids) || ids.length === 0 || !ids.every((id) => typeof id === "string" && id)) {
    return { success: false, error: "No images to delete." };
  }

  try {
    const rows = await prisma.umobileModemImage.findMany({
      where: { id: { in: ids } },
      select: { id: true, r2Key: true },
    });
    const files = await Promise.allSettled(
      rows.filter((row) => !row.r2Key.includes("/pending-")).map((row) => deleteFromR2(row.r2Key)),
    );
    // Same rule as a single delete: a file that R2 refuses does not keep its row.
    const failed = files.filter((file) => file.status === "rejected");
    if (failed.length > 0) {
      console.error(`adminDeleteAllUmobileImages r2: ${failed.length} failed`, failed[0].reason);
    }
    const { count } = await prisma.umobileModemImage.deleteMany({
      where: { id: { in: rows.map((row) => row.id) } },
    });
    return { success: true, deleted: count };
  } catch (error) {
    console.error(
      "adminDeleteAllUmobileImages error:",
      error instanceof Error ? error.message : error,
    );
    return { success: false, error: "Delete failed. Try again." };
  }
}
