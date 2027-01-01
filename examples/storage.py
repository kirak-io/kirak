"""
8. Storage - File & Image Upload

This example demonstrates how to use the storage module for:
- Image uploads with automatic compression and resizing
- Thumbnail generation (single and multiple sizes)
- Background thumbnail processing
- Document/file uploads (PDF, DOCX, etc.)
- Deleting files and thumbnails
- Getting public and presigned URLs
- Listing files
- Using hooks to react to uploads

Prerequisites:
- Install: pip install kirak[storage]
  (Google Cloud Storage: kirak[storage-gcs]; Azure Blob: kirak[storage-azure])
- Declare provider instances in kirak.json (see below)

Supported provider types (kirak.json settings; credentials are environment variables,
KIRAK_STORAGE_<INSTANCE>_<FIELD>):
- local   (local disk)              {"upload_dir": "assets/media"}
- aws     (AWS S3)                  {"aws_bucket": "b", "aws_region": "eu-west-1"}
- wasabi  (Wasabi)                  {"aws_bucket": "b"}
- r2      (Cloudflare R2)           {"aws_bucket": "b", "account_id": "<32 hex>",
                                     "public_url": "https://pub-xxxx.r2.dev"}
- spaces  (DigitalOcean Spaces)     {"aws_bucket": "b", "aws_region": "fra1"}
- cubbit  (Cubbit DS3)              {"aws_bucket": "b"}
- ovh     (OVHcloud)                {"aws_bucket": "b", "aws_region": "gra"}
- b2      (Backblaze B2)            {"aws_bucket": "b", "aws_region": "us-west-004"}
- gcs     (Google Cloud Storage)    {"bucket": "b"}
- azure   (Azure Blob Storage)      {"container": "c", "account_name": "myaccount"}
The S3-type instances read ACCESS_KEY and SECRET_KEY, gcs reads CREDENTIALS_JSON (or
uses Application Default Credentials), azure reads CONNECTION_STRING or ACCOUNT_KEY (or
uses the app's Azure identity). "kirak providers storage <type>" lists every setting.

kirak.json (required for this example):
    {
      "modules": ["storage"],
      "storage": {
        "default_provider": "local",
        "providers": {
          "local":   {"type": "local", "upload_dir": "assets/media"},
          "public":  {"type": "local", "upload_dir": "assets/public", "visibility": "public"},
          "archive": {"type": "aws", "aws_bucket": "my-archive-bucket"}
        }
      }
    }

Pass "provider" in a call (or as a form field / query param on the HTTP routes)
to use a non-default instance, e.g. "provider": "archive". Upload responses
include the "provider" that stored the file; keep it next to the path, because
delete/get_url/list need it for files that are not on the default instance.

Visibility (public vs private):
- An instance is "private" by default: get_url returns a signed URL that expires, and a
  local instance serves files only through a signature-checked route. Private files
  (invoices, KYC) go on such an instance, below the default "local".
- Set "visibility": "public" for assets meant to be world-readable (avatars, banners);
  get_url then returns a permanent URL. The "public" instance above is for those.
- For a PRIVATE file, persist result["data"]["path"] (not the signed "url", which
  expires) and call get_url to make a fresh URL when you serve it. For a PUBLIC file the
  returned "url" is permanent, so storing it is fine. A private local instance needs
  KIRAK_STORAGE_URL_SIGNING_KEY (or the JWT secret) set.
"""

from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import BackgroundTasks, Depends, File, Form, Request, UploadFile, HTTPException
from kirak import create_kirak_app
from kirak.auth.caller import requires
from kirak.core.context import as_system, get_user_context, reset_user_context, set_user_context
from kirak.core.exceptions import KirakException

app = create_kirak_app(
    models_path="./models/",
)


async def as_caller(request: Request):
    """Run the route's storage calls as the request's caller.

    Storage refuses guests, and a user's files live under "{user_id}/". Kirak resolves
    the caller from the token or API key and rejects a missing or invalid credential.
    In a job or a script, set the system identity instead:
    set_user_context({"role": "system", "user_id": None, "token": None}).
    """
    kirak = app.get_kirak()
    caller = (await kirak.auth.get_current_user({"request": request})).get("data") or {}
    token = set_user_context(caller)
    try:
        yield caller
    finally:
        reset_user_context(token)


# Checked before the upload, so a refused caller leaves no file behind
admin_only = Depends(requires("Admin"))


# ==============================================================================
# IMAGE UPLOADS
# ==============================================================================

@app.post("/api/me/avatar")
async def upload_avatar(file: UploadFile = File(...), caller: dict = Depends(as_caller)):
    """
    Upload the caller's avatar with auto-generated thumbnails.

    - Compresses and caps the original at 2000x2000 (kirak.json defaults)
    - Generates sm (100x100) and md (300x300) variants
    - Saves all URLs to the caller's profile (models/profiles.json): Kirak's own users
      model takes no extra fields, so an app keeps them in a model of its own
    """
    kirak = app.get_kirak()

    file_bytes = await file.read()

    try:
        result = await kirak.storage.upload_image({
            "file": file_bytes,
            "filename": file.filename,
            # Storage adds the "{user_id}/" folder for a user, but takes an admin's path as given.
            # No extension: the stored path takes the uploaded file's own.
            "path": f"{caller['user_id']}/images/avatar",
            "provider": "public",  # avatars are public web assets -> permanent URLs
            "thumbnails": [
                {"name": "sm", "width": 100, "height": 100},
                {"name": "md", "width": 300, "height": 300},
            ]
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    # A public instance returns permanent URLs, so storing them is fine.
    await kirak.upsert("profiles",
        where={"user_id": caller["user_id"]},
        data={
            "avatar_path":   result["data"]["path"],
            "avatar_url":    result["data"]["original"],
            "avatar_sm":     result["data"]["thumbnails"]["sm"],
            "avatar_md":     result["data"]["thumbnails"]["md"],
        },
    )

    return result


@app.post("/api/articles/{article_id}/cover", dependencies=[admin_only])
async def upload_article_cover(
    article_id: str,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
):
    """
    Upload an article cover image with background thumbnail processing.

    The original is uploaded and the URL returned immediately.
    Thumbnails are generated and uploaded in the background.

    Requires "thumbnail_mode": "background" in kirak.json; with "sync" the thumbnails are
    ready when the route answers.
    """
    kirak = app.get_kirak()

    file_bytes = await file.read()

    try:
        result = await kirak.storage.upload_image({
            "file": file_bytes,
            "filename": file.filename,
            "path": f"images/articles/{article_id}_cover",
            "provider": "public",                # covers are shown on the public site
            "thumbnails": [
                {"name": "sm", "width": 400,  "height": 300},
                {"name": "lg", "width": 1200, "height": 800},
            ],
            "background_tasks": background_tasks # required for background mode
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    # result["data"]["processing"] == True means thumbnails are still being generated
    # The thumbnail URLs are still returned (predicted, deterministic naming), so an app with
    # an articles model can save them now, as upload_product_image does below.
    return result


@app.post("/api/products/{product_id}/images", dependencies=[admin_only])
async def upload_product_image(
    product_id: str,
    file: UploadFile = File(...),
    slot: int = 1,   # product image slot (1, 2, 3...)
):
    """
    Upload a product image with custom thumbnail sizes.
    Products need multiple sizes for grid, detail, and zoom views.
    """
    kirak = app.get_kirak()

    file_bytes = await file.read()

    try:
        result = await kirak.storage.upload_image({
            "file": file_bytes,
            "filename": file.filename,
            "path": f"images/products/{product_id}/image_{slot}",
            "provider": "public",   # product images are public web assets -> permanent URLs
            "thumbnails": [
                {"name": "thumb",  "width": 80,   "height": 80},   # cart/grid
                {"name": "medium", "width": 400,  "height": 400},  # product card
                {"name": "large",  "width": 1000, "height": 1000}, # detail view
            ]
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    # One row per slot (models/product_images.json): a new upload replaces the old one
    await kirak.upsert("product_images",
        where={"product_id": product_id, "slot": slot},
        data={
            "url":         result["data"]["original"],
            "url_thumb":   result["data"]["thumbnails"]["thumb"],
            "url_medium":  result["data"]["thumbnails"]["medium"],
            "url_large":   result["data"]["thumbnails"]["large"],
        },
    )

    return result


@app.post("/api/banners/upload", dependencies=[Depends(as_caller)])
async def upload_banner(file: UploadFile = File(...)):
    """
    Upload a banner image -- no thumbnails, just compress and resize.
    """
    kirak = app.get_kirak()

    file_bytes = await file.read()

    safe_name = Path(file.filename).name  # strip any directory components
    try:
        result = await kirak.storage.upload_image({
            "file": file_bytes,
            "filename": file.filename,
            "path": f"images/banners/{safe_name}",
            "provider": "public",   # banners are shown on the public site
            # No thumbnails param = just compress + resize, no variants
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    return result


# ==============================================================================
# FILE (DOCUMENT) UPLOADS
# ==============================================================================

async def save_document(upload: dict, doc_type: str, status: str = "stored"):
    """Record an uploaded private file in the documents model, for the caller."""
    kirak = app.get_kirak()

    # The fields a user may not write (models/documents.json) are set as system, so nobody
    # can point a row at a file they did not upload, or approve their own document.
    user_id = get_user_context()["user_id"]
    with as_system():
        return await kirak.create("documents", {
            "user_id":      user_id,
            "doc_type":     doc_type,
            "filename":     upload["data"]["filename"],
            "storage_path": upload["data"]["path"],  # not the signed URL, which expires
            "status":       status,
        })


@app.post("/api/documents/upload", dependencies=[Depends(as_caller)])
async def upload_document(file: UploadFile = File(...)):
    """
    Upload a document (PDF, DOCX, XLSX, etc.).

    Validates extension against file_allowed_types (kirak.json)
    and size against file_max_size (kirak.json).
    Answers with the id of the documents row, which the download and delete routes take.
    """
    kirak = app.get_kirak()

    file_bytes = await file.read()

    safe_name = Path(file.filename).name  # strip any directory components
    try:
        result = await kirak.storage.upload_file({
            "file": file_bytes,
            "filename": file.filename,
            "path": f"files/documents/{uuid4().hex}_{safe_name}",  # two uploads may share a name
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    # result["data"]: {"url": "...", "path": "...", "filename": "...", "size": 204800, "mime_type": "..."}
    return await save_document(result, "document")


@app.post("/api/orders/{order_id}/invoice", dependencies=[admin_only])
async def upload_invoice(order_id: str, file: UploadFile = File(...)):
    """
    Upload an invoice PDF and attach it to an order.
    """
    kirak = app.get_kirak()

    file_bytes = await file.read()

    try:
        # Default (private) instance: the invoice is not world-readable.
        result = await kirak.storage.upload_file({
            "file": file_bytes,
            "filename": file.filename,
            "path": f"files/invoices/order_{order_id}_{Path(file.filename).name}",
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    # Persist the path, not the signed URL (which expires). Serve it later with get_url.
    await kirak.update("orders",
        where={"id": order_id},
        data={"invoice_path": result["data"]["path"]},
    )

    return result


@app.post("/api/me/kyc", dependencies=[Depends(as_caller)])
async def upload_kyc_document(
    doc_type: Literal["passport", "license", "id_card"],
    file: UploadFile = File(...),
):
    """
    Upload a KYC verification document for the caller.
    """
    kirak = app.get_kirak()

    file_bytes = await file.read()

    try:
        result = await kirak.storage.upload_file({
            "file": file_bytes,
            "filename": file.filename,
            "path": f"files/kyc/{doc_type}_{uuid4().hex}_{Path(file.filename).name}",
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    return await save_document(result, doc_type, status="pending_review")


# ==============================================================================
# DELETE FILES
# ==============================================================================

@app.delete("/api/me/avatar")
async def delete_avatar(caller: dict = Depends(as_caller)):
    """
    Delete the caller's avatar and all its thumbnail variants.
    """
    kirak = app.get_kirak()

    profile = await kirak.fetch("profiles", {"user_id": caller["user_id"]})
    if not profile["data"] or not profile["data"][0]["avatar_path"]:
        raise HTTPException(status_code=404, detail="No avatar to delete")

    try:
        result = await kirak.storage.delete({
            "path": profile["data"][0]["avatar_path"],
            "provider": "public",     # same instance the avatar was uploaded to
            "with_thumbnails": True,  # also deletes every thumbnail of the image
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    # Clear the path and URLs from the database
    await kirak.update("profiles",
        where={"user_id": caller["user_id"]},
        data={"avatar_path": None, "avatar_url": None, "avatar_sm": None, "avatar_md": None},
    )

    return result


@app.delete("/api/documents/{document_id}", dependencies=[Depends(as_caller)])
async def delete_document(document_id: str):
    """
    Delete a document from storage and remove from database.
    """
    kirak = app.get_kirak()

    # Fetch the document path first
    doc = await kirak.fetch("documents", {"id": document_id})
    if not doc["data"]:
        raise HTTPException(status_code=404, detail="Document not found")

    file_path = doc["data"][0]["storage_path"]

    try:
        result = await kirak.storage.delete({"path": file_path})
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    await kirak.destroy("documents", {"id": document_id})

    return result


# ==============================================================================
# URL GENERATION
# ==============================================================================

@app.get("/api/files/{file_path:path}/url", dependencies=[Depends(as_caller)])
async def get_file_url(file_path: str, expires: int = None):
    """
    Get the URL for a stored file.

    - Private instance (default): a signed URL that expires (expires seconds, or
      storage.signed_url_ttl). Call this each time you serve a private file.
    - Public instance: a permanent URL.
    """
    kirak = app.get_kirak()

    try:
        result = await kirak.storage.get_url({"path": file_path, "expires": expires})
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    return result


@app.get("/api/documents/{document_id}/download", dependencies=[Depends(as_caller)])
async def get_document_download_url(document_id: str):
    """
    Generate a time-limited download URL for a private document.
    Presigned URLs expire in 15 minutes -- good for secure downloads.
    """
    kirak = app.get_kirak()

    doc = await kirak.fetch("documents", {"id": document_id})
    if not doc["data"]:
        raise HTTPException(status_code=404, detail="Document not found")

    file_path = doc["data"][0]["storage_path"]

    result = await kirak.storage.get_url({"path": file_path, "expires": 900})

    return result


# ==============================================================================
# LIST FILES
# ==============================================================================

@app.get("/api/storage/list", dependencies=[Depends(as_caller)])
async def list_files(prefix: str = ""):
    """
    List all files under a path prefix.

    Examples:
        GET /api/storage/list?prefix=images/avatars/
        GET /api/storage/list?prefix=files/invoices/
    """
    kirak = app.get_kirak()

    try:
        result = await kirak.storage.list({"prefix": prefix})
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    return result


@app.get("/api/products/{product_id}/images")
async def list_product_images(product_id: str):
    """
    List all uploaded images for a product.

    Read from the model, not from storage: storage.list shows a user only their own files.
    """
    kirak = app.get_kirak()
    return await kirak.fetch("product_images", {"product_id": product_id}, order_by="slot")


# ==============================================================================
# HOOKS
# ==============================================================================

def on_kirak_ready(kirak):
    """
    Register storage hooks.
    These fire automatically around every upload/delete operation.
    """

    @kirak.storage.hook("after_upload_image")
    async def on_image_uploaded(result):
        """Log every image upload, or trigger downstream processing.

        This hook only fires on success -- upload_image raises KirakException
        on failure, so after_upload_image never sees a failed result.
        """
        print(f"[storage] Image uploaded: {result['data']['original']}")
        if result["data"].get("thumbnails"):
            print(f"[storage] Thumbnails: {list(result['data']['thumbnails'].keys())}")
        return result

    @kirak.storage.hook("after_upload_file")
    async def on_file_uploaded(result):
        """Log every file upload (fires only on success -- see note above)."""
        print(f"[storage] File uploaded: {result['data']['url']} ({result['data']['size']} bytes)")
        return result


app_with_hooks = create_kirak_app(
    models_path="./models/",
    on_kirak_ready=on_kirak_ready,
)


# ==============================================================================
# ENVIRONMENT CONFIGURATION REFERENCE
# ==============================================================================
"""
kirak.json "storage" section (see the top of this file for the provider entries):

    "default_provider": "local",
    "providers": { ... },

    "image_allowed_types": "jpg,jpeg,png,webp,gif",
    "image_max_size": "5mb",
    "image_compress_quality": 85,
    "image_max_width": 2000,
    "image_max_height": 2000,
    "file_allowed_types": "pdf,doc,docx,xls,xlsx,csv,txt,zip",
    "file_max_size": "10mb",
    "default_thumbnails": "sm:100x100,md:300x300,lg:600x600",
    "thumbnail_mode": "sync",                     (sync | background)
    "signed_url_ttl": 3600                        (lifetime of a private instance's signed URLs)

Provider settings live in each provider entry:
    local:        "upload_dir", "visibility"      (visibility: private (default) | public)
    aws, wasabi:  "aws_bucket", "aws_region", "endpoint_url", "visibility"

Credentials are environment variables, one set per S3-type instance:
    KIRAK_STORAGE_<INSTANCE>_ACCESS_KEY     e.g. KIRAK_STORAGE_ARCHIVE_ACCESS_KEY
    KIRAK_STORAGE_<INSTANCE>_SECRET_KEY
"""


if __name__ == "__main__":
    import uvicorn

    print("Storage Example")
    print("Docs: http://localhost:8000/docs")
    print("")
    print("Declare provider instances in kirak.json:")
    print("  type local   (default, no extra setup)")
    print("  type aws      (KIRAK_STORAGE_<INSTANCE>_ACCESS_KEY/SECRET_KEY, or the AWS credential chain)")
    print("  type wasabi   (requires KIRAK_STORAGE_<INSTANCE>_ACCESS_KEY/SECRET_KEY)")
    print("")

    uvicorn.run("storage:app", host="0.0.0.0", port=8000, reload=True)
