"""Initialize the dedicated local bucket without exposing a storage console."""

import json
import os
import time

import boto3
import uvicorn
from botocore.exceptions import ClientError, EndpointConnectionError

bucket = os.environ["S3_BUCKET"]
client = boto3.client("s3", endpoint_url=os.environ["S3_ENDPOINT"], region_name="us-east-1")
for attempt in range(30):
    try:
        try:
            client.head_bucket(Bucket=bucket)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise
            client.create_bucket(Bucket=bucket)
        client.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
        break
    except EndpointConnectionError:
        if attempt == 29:
            raise
        time.sleep(2)

os.environ["IDENTITIES"] = json.dumps(
    [
        {
            "actor": "local",
            "token": os.environ.pop("CALL_ARCHIVE_TOKEN"),
            "personal": True,
            "permissions": ["read", "edit", "import", "asr"],
        }
    ]
)
uvicorn.run("archive.api:app", host="0.0.0.0", port=8080, access_log=False)
