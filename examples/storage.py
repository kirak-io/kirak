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
from fastapi import BackgroundTasks, Depends, File, Form, Request, UploadFile, HTTPException
from kirak import create_kirak_app
from kirak.core.context import reset_user_context, set_user_context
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


# ==============================================================================
# IMAGE UPLOADS
# ==============================================================================

@app.post("/api/users/{user_id}/avatar", dependencies=[Depends(as_caller)])
async def upload_avatar(user_id: str, file: UploadFile = File(...)):
    """
    Upload a user avatar with auto-generated thumbnails.

    - Compresses and caps the original at 2000x2000 (env defaults)
    - Generates sm (100x100) and md (300x300) variants
    - Saves all URLs to the users table
    """
    kirak = app.get_kirak()

    file_bytes = await file.read()

    try:
        result = await kirak.storage.upload_image({
            "file": file_bytes,
            "filename": file.filename,
            "path": f"images/avatars/user_{user_id}.jpg",
            "provider": "public",  # avatars are public web assets -> permanent URLs
            "thumbnails": [
                {"name": "sm", "width": 100, "height": 100},
                {"name": "md", "width": 300, "height": 300},
            ]
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    # A public instance returns permanent URLs, so storing them is fine.
    await kirak.update("users", {
        "where": {"id": user_id},
        "data": {
            "avatar_url":    result["data"]["original"],
            "avatar_sm":     result["data"]["thumbnails"]["sm"],
            "avatar_md":     result["data"]["thumbnails"]["md"],
        }
    })

    return result


@app.post("/api/articles/{article_id}/cover", dependencies=[Depends(as_caller)])
async def upload_article_cover(
    article_id: str,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
):
    """
    Upload an article cover image with background thumbnail processing.

    The original is uploaded and the URL returned immediately.
    Thumbnails are generated and uploaded in the background.

    Requires: thumbnail_mode=background (kirak.json)
              default_thumbnails=sm:400x300,lg:1200x800 (kirak.json)
    """
    kirak = app.get_kirak()

    file_bytes = await file.read()

    try:
        result = await kirak.storage.upload_image({
            "file": file_bytes,
            "filename": file.filename,
            "path": f"images/articles/{article_id}_cover.jpg",
            "provider": "public",                # covers are shown on the public site
            "thumbnails": True,                  # use default_thumbnails from kirak.json
            "background_tasks": background_tasks # required for background mode
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    # result["data"]["processing"] == True means thumbnails are still being generated
    # The thumbnail URLs are still returned (predicted, deterministic naming)
    await kirak.update("articles", {
        "where": {"id": article_id},
        "data": {
            "cover_url":        result["data"]["original"],
            "cover_sm":         result["data"]["thumbnails"].get("sm"),
            "cover_lg":         result["data"]["thumbnails"].get("lg"),
            "cover_processing": result["data"].get("processing", False),
        }
    })

    return result


@app.post("/api/products/{product_id}/images", dependencies=[Depends(as_caller)])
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
            "path": f"images/products/{product_id}/image_{slot}.jpg",
            "provider": "public",   # product images are public web assets -> permanent URLs
            "thumbnails": [
                {"name": "thumb",  "width": 80,   "height": 80},   # cart/grid
                {"name": "medium", "width": 400,  "height": 400},  # product card
                {"name": "large",  "width": 1000, "height": 1000}, # detail view
            ]
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    # Save to product_images table
    await kirak.create("product_images", {
        "data": {
            "product_id":  product_id,
            "slot":        slot,
            "url":         result["data"]["original"],
            "url_thumb":   result["data"]["thumbnails"]["thumb"],
            "url_medium":  result["data"]["thumbnails"]["medium"],
            "url_large":   result["data"]["thumbnails"]["large"],
        }
    })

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

@app.post("/api/documents/upload", dependencies=[Depends(as_caller)])
async def upload_document(file: UploadFile = File(...)):
    """
    Upload a document (PDF, DOCX, XLSX, etc.).

    Validates extension against file_allowed_types (kirak.json)
    and size against file_max_size (kirak.json).
    """
    kirak = app.get_kirak()

    file_bytes = await file.read()

    safe_name = Path(file.filename).name  # strip any directory components
    try:
        result = await kirak.storage.upload_file({
            "file": file_bytes,
            "filename": file.filename,
            "path": f"files/documents/{safe_name}",
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    # result["data"]: {"url": "...", "filename": "...", "size": 204800, "mime_type": "..."}
    return result


@app.post("/api/orders/{order_id}/invoice", dependencies=[Depends(as_caller)])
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
            "path": f"files/invoices/order_{order_id}_{file.filename}",
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    # Persist the path, not the signed URL (which expires). Serve it later with get_url.
    await kirak.update("orders", {
        "where": {"id": order_id},
        "data": {"invoice_path": result["data"]["path"]}
    })

    return result


@app.post("/api/users/{user_id}/kyc", dependencies=[Depends(as_caller)])
async def upload_kyc_document(
    user_id: str,
    doc_type: str,   # passport, license, id_card
    file: UploadFile = File(...),
):
    """
    Upload a KYC verification document for a user.
    """
    kirak = app.get_kirak()

    file_bytes = await file.read()

    try:
        result = await kirak.storage.upload_file({
            "file": file_bytes,
            "filename": file.filename,
            "path": f"files/kyc/user_{user_id}/{doc_type}_{file.filename}",
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    # KYC documents are private: store the path (not the signed URL) and sign on demand.
    await kirak.update("users", {
        "where": {"id": user_id},
        "data": {
            f"kyc_{doc_type}_path":   result["data"]["path"],
            f"kyc_{doc_type}_status": "pending_review",
        }
    })

    return result


# ==============================================================================
# DELETE FILES
# ==============================================================================

@app.delete("/api/users/{user_id}/avatar", dependencies=[Depends(as_caller)])
async def delete_avatar(user_id: str):
    """
    Delete a user's avatar and all its thumbnail variants.
    """
    kirak = app.get_kirak()

    try:
        result = await kirak.storage.delete({
            "path": f"images/avatars/user_{user_id}.jpg",
            "provider": "public",     # same instance the avatar was uploaded to
            "with_thumbnails": True,  # also deletes every thumbnail of the image
        })
    except KirakException as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)

    # Clear URLs from database
    await kirak.update("users", {
        "where": {"id": user_id},
        "data": {"avatar_url": None, "avatar_sm": None, "avatar_md": None}
    })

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


@app.get("/api/products/{product_id}/images", dependencies=[Depends(as_caller)])
async def list_product_images(product_id: str):
    """
    List all uploaded images for a product.
    """
    kirak = app.get_kirak()

    result = await kirak.storage.list({"prefix": f"images/products/{product_id}/"})

    return {
        "product_id": product_id,
        "images": result["data"]["files"]
    }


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
