import functions_framework
import os
import re
import json
import logging
import tempfile
from datetime import datetime
from google.cloud import storage, bigquery
from google.cloud.exceptions import Conflict
import pyarrow as pa
import pyarrow.parquet as pq

# Setup logger
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


def parse_devices(value):
    """Parse the optional 'devices' request value (list or comma/space separated string of 8-character device IDs)."""
    items = value if isinstance(value, list) else re.split(r"[,;\s]+", str(value).strip())
    devices = []
    for item in items:
        item = str(item).strip().upper()
        if item and item not in devices:
            devices.append(item)
    invalid = [d for d in devices if not re.match(r"^[0-9A-F]{8}$", d)]
    if invalid or not devices:
        raise ValueError(f"Invalid devices value '{value}': Use 8-character device IDs, e.g. 2F6913DB,3B912722 "
                         f"(invalid: {', '.join(invalid) or 'none given'})")
    return devices


def crawl(output_bucket, prefix=None):
    """List the blobs (all, or below a prefix) to get all unique device_id/message and aggregations folders."""
    prefixes = set()
    devices = set()
    agg_prefixes = set()  # For storing aggregations subfolders
    for blob in output_bucket.list_blobs(prefix=prefix):
        parts = blob.name.split('/')
        if len(parts) >= 3:
            top_prefix, message = parts[:2]

            # Handle device IDs
            if re.match(r"^[0-9A-F]{8}$", top_prefix):  # Ensure only valid device IDs
                prefixes.add(f"{top_prefix}/{message}")
                devices.add(top_prefix)

            # Handle aggregations folder
            elif top_prefix == "aggregations" and message != "devicemeta":  # devicemeta is handled separately
                agg_prefixes.add(f"{top_prefix}/{message}")
    return prefixes, devices, agg_prefixes


@functions_framework.http
def map_bigquery_tables(request):
    """HTTP Cloud Function to map tables in BigQuery based on parquet files in a bucket.

    Mapping modes:
    - Full (default, no devices in the request): Delete all tables and map every device and the aggregations/ folder
    - Devices (JSON body {"devices": ["2F6913DB", "3B912722"]} or ?devices=2F6913DB,3B912722): Only re-map the tables
      of these devices (+ their messages table), rebuild the devicemeta file and add aggregations tables that do not
      exist yet. All other tables stay as they are. The devices apply to this one request only (e.g. Cloud Scheduler
      runs without a body are full mappings)
    Args:
        request (flask.Request): The request object.
    Returns:
        A response with the mapping results.
    """
    # Get environment variables
    bucket_output_name = os.environ.get('OUTPUT_BUCKET')
    bucket_input_name = os.environ.get('INPUT_BUCKET')
    dataset_id = os.environ.get('DATASET_ID')

    # Log the start of execution
    logger.info(f"\n\nStarting BigQuery table mapping - will trawl bucket '{bucket_output_name}' to identify BigQuery tables based on the Parquet data lake structure")

    if not bucket_output_name or not bucket_input_name or not dataset_id:
        return ({
            'status': 'error',
            'message': 'Missing required environment variables: OUTPUT_BUCKET, INPUT_BUCKET and/or DATASET_ID'
        }, 400)

    # Optional devices for this request only (devices mode)
    body = request.get_json(silent=True) if request is not None else None
    devices_value = (body.get('devices') if isinstance(body, dict) else None) or \
        (request.args.get('devices') if request is not None else None)
    try:
        selected_devices = parse_devices(devices_value) if devices_value else None
    except ValueError as e:
        print(f"ERROR: {e}")
        return ({'status': 'error', 'message': str(e)}, 400)
    mapping_mode = "full" if selected_devices is None else f"devices {', '.join(selected_devices)}"
    print(f"Mapping mode: {mapping_mode}")

    storage_client = storage.Client()
    client = bigquery.Client()
    
    try:
        output_bucket = storage_client.get_bucket(bucket_output_name)
        input_bucket = storage_client.get_bucket(bucket_input_name)
    except Exception as e:
        return ({
            'status': 'error',
            'message': f'Failed to get bucket {bucket_output_name}: {str(e)}'
        }, 500)
    
    results = {
        'deleted': [],
        'created': [],
        'failed': []
    }
    
    # Track failed Parquet files for error reporting
    failed_parquet_files = []
    execution_time = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    
    # Get project ID from the BigQuery client (for table naming)
    project_id = client.project
    dataset_ref = client.dataset(dataset_id)
    
    def delete_tables(tables):
        deleted_count = 0
        for table in tables:
            try:
                client.delete_table(table.reference)
                logger.info(f"- Deleted table {table.table_id}")
                results['deleted'].append({
                    'table_id': table.table_id
                })
                deleted_count += 1
            except Exception as e:
                logger.warning(f"Failed to delete table {table.table_id}: {e}")
        return deleted_count

    if selected_devices is None:
        # Delete all existing tables in the dataset
        logger.info(f"Deleting all existing tables in dataset {dataset_id}...")
        deleted_count = delete_tables(list(client.list_tables(dataset_ref)))
        logger.info(f"Deleted {deleted_count} existing tables from dataset {dataset_id}")

        # Crawl the bucket to get all unique combinations of device_id and message
        prefixes, devices, agg_prefixes = crawl(output_bucket)
        meta_devices = devices
    else:
        # Devices mode: The dataset must exist (a full mapping maps all other devices)
        try:
            client.get_dataset(dataset_ref)
        except Exception as e:
            message = f"Dataset {dataset_id} not found ({e}): Run a full mapping first (without devices)"
            print(f"ERROR: {message}")
            return ({'status': 'error', 'message': message}, 400)

        # All device folders (for the devicemeta table), then the folders of the selected devices only
        top_level = output_bucket.list_blobs(delimiter="/")
        for _ in top_level:
            pass
        meta_devices = {p.rstrip("/") for p in top_level.prefixes if re.match(r"^[0-9A-F]{8}/$", p)}
        prefixes, devices = set(), set()
        for device_id in selected_devices:
            if device_id not in meta_devices:
                print(f"WARNING: No folder {device_id}/ in {bucket_output_name} (no Parquet files yet?) - nothing to "
                      f"map for {device_id}")
                continue
            device_prefixes, device_ids, _ = crawl(output_bucket, f"{device_id}/")
            prefixes |= device_prefixes
            devices |= device_ids
        if not devices:
            print(f"Table mapping finished ({mapping_mode}): No device to map")
            return {'status': 'success', 'message': 'No device to map', 'mode': mapping_mode, 'results': results}
        _, _, agg_prefixes = crawl(output_bucket, "aggregations/")

        # Delete the existing tables of the selected devices (aggregation tables that exist are kept below)
        logger.info(f"Deleting the existing tables of {len(devices)} device(s) in dataset {dataset_id}...")
        device_tables = [t for t in client.list_tables(dataset_ref)
                         if any(t.table_id.startswith(f"tbl_{d}_") for d in devices)]
        deleted_count = delete_tables(device_tables)
        logger.info(f"Deleted {deleted_count} existing tables from dataset {dataset_id}")

    # Ensure meta Parquet files are always created before table mappings
    metadata_list = []
    for device_id in meta_devices:
        device_json_path = f"{device_id}/device.json"
        metaname = device_id.upper()
        
        try:
            # Use input bucket for device.json files
            blob = input_bucket.blob(device_json_path)
            device_meta = json.loads(blob.download_as_text())
            log_meta = device_meta.get("log_meta", "")
            if log_meta:
                metaname = f"{log_meta} ({device_id.upper()})"
        except Exception as e:
            print(f"Unable to extract meta data from device.json for {device_id}: {e}")
        
        metadata_list.append({"MetaName": metaname, "DeviceId": device_id})

    # Save metadata to Parquet
    meta_path = "aggregations/devicemeta/2024/01/01/devicemeta.parquet"
    meta_table_id = f"{project_id}.{dataset_id}.tbl_aggregations_devicemeta"
    if metadata_list:
        meta_table = pa.Table.from_pydict({
            "MetaName": [item['MetaName'] for item in metadata_list],
            "DeviceId": [item['DeviceId'] for item in metadata_list]
        })
        
        with tempfile.NamedTemporaryFile(suffix=".parquet", delete=False) as temp_file:
            pq.write_table(meta_table, temp_file.name, compression='snappy')
            blob = output_bucket.blob(meta_path)
            blob.upload_from_filename(temp_file.name)
            print(f"Device meta Parquet file successfully written to gs://{bucket_output_name}/{meta_path}")

    # Create external table for devicemeta
    source_uris = [f"gs://{bucket_output_name}/{meta_path}"]
    external_config = bigquery.ExternalConfig('PARQUET')
    external_config.source_uris = source_uris
    external_config.autodetect = True
    meta_table = bigquery.Table(meta_table_id)
    meta_table.external_data_configuration = external_config
    try:
        client.create_table(meta_table)
        print(f"- Created devicemeta table {meta_table_id}")
        results['created'].append({
            'table_id': meta_table_id
        })
    except Conflict:
        print(f"- Devicemeta table {meta_table_id} already exists")
    except Exception as e:
        print(f"- Failed to create devicemeta table {meta_table_id}: {e}")
        results['failed'].append({
            'table_id': meta_table_id,
            'error': str(e)
        })

    # Process each device ID to create a messages table
    for device_id in devices:
        messages = set()
        for prefix in prefixes:
            if prefix.startswith(device_id):
                _, message = prefix.split('/')
                messages.add(message)
        
        messages_list = list(messages)
        messages_path = f"{device_id}/messages/2024/01/01/messages.parquet"
        messages_table_id = f"{project_id}.{dataset_id}.tbl_{device_id}_messages"
        
        # Create and upload messages Parquet file
        messages_table = pa.Table.from_pydict({"MessageName": messages_list})
        with tempfile.NamedTemporaryFile(suffix=".parquet", delete=False) as temp_file:
            pq.write_table(messages_table, temp_file.name, compression='snappy')
            blob = output_bucket.blob(messages_path)
            blob.upload_from_filename(temp_file.name)
            print(f"Messages Parquet file successfully written to gs://{bucket_output_name}/{messages_path}")
        
        # Create external table for messages
        source_uris = [f"gs://{bucket_output_name}/{messages_path}"]
        external_config.source_uris = source_uris
        messages_table = bigquery.Table(messages_table_id)
        messages_table.external_data_configuration = external_config
        try:
            client.create_table(messages_table)
            print(f"- Created messages table {messages_table_id}")
            results['created'].append({
                'table_id': messages_table_id
            })
        except Conflict:
            print(f"- Messages table {messages_table_id} already exists")

    # Process each unique device_id/message combination
    for prefix in prefixes:
        device_id, message = prefix.split('/')
        table_id = f"{project_id}.{dataset_id}.tbl_{device_id}_{message}"
        
        # Find and validate first Parquet file in prefix
        sample_blobs = list(output_bucket.list_blobs(prefix=prefix, max_results=5))
        sample_parquet = next((b for b in sample_blobs if b.name.endswith('.parquet')), None)
        
        if sample_parquet:
            try:
                # Validate Parquet file using pyarrow
                with tempfile.NamedTemporaryFile(suffix=".parquet", delete=False) as temp_file:
                    sample_parquet.download_to_filename(temp_file.name)
                    _ = pq.read_table(temp_file.name)
            except Exception as e:
                sample_path = f"gs://{bucket_output_name}/{sample_parquet.name}"
                print(f"ERROR: Failed to validate Parquet file: {sample_path}")
                print(f"  Exception: {e}")
                failed_parquet_files.append(sample_path)
                continue
        
        # Define source URI
        source_uris = [f"gs://{bucket_output_name}/{prefix}/*"]
        
        # Create external table in BigQuery
        external_config = bigquery.ExternalConfig('PARQUET')
        external_config.source_uris = source_uris
        external_config.autodetect = True
        external_config.ignore_unknown_values = True
        
        table = bigquery.Table(table_id)
        table.external_data_configuration = external_config
        
        try:
            client.create_table(table)
            print(f"- Created table {table_id}")
            results['created'].append({
                'table_id': table_id
            })
        except Conflict:
            print(f"- Table {table_id} already exists")

    # Process each unique aggregation/subfolder combination
    for agg_prefix in agg_prefixes:
        _, subfolder = agg_prefix.split('/')
        table_id = f"{project_id}.{dataset_id}.tbl_{agg_prefix.replace('/', '_')}"
        
        # Find and validate first Parquet file in prefix
        sample_blobs = list(output_bucket.list_blobs(prefix=agg_prefix, max_results=5))
        sample_parquet = next((b for b in sample_blobs if b.name.endswith('.parquet')), None)
        
        if sample_parquet:
            try:
                # Validate Parquet file using pyarrow
                with tempfile.NamedTemporaryFile(suffix=".parquet", delete=False) as temp_file:
                    sample_parquet.download_to_filename(temp_file.name)
                    _ = pq.read_table(temp_file.name)
            except Exception as e:
                sample_path = f"gs://{bucket_output_name}/{sample_parquet.name}"
                print(f"ERROR: Failed to validate Parquet file: {sample_path}")
                print(f"  Exception: {e}")
                failed_parquet_files.append(sample_path)
                continue
        
        # Define source URI
        source_uris = [f"gs://{bucket_output_name}/{agg_prefix}/*"]
        
        # Create external table in BigQuery
        external_config = bigquery.ExternalConfig('PARQUET')
        external_config.source_uris = source_uris
        external_config.autodetect = True
        external_config.ignore_unknown_values = True
        
        table = bigquery.Table(table_id)
        table.external_data_configuration = external_config
        
        try:
            client.create_table(table)
            print(f"- Created aggregation table {table_id}")
            results['created'].append({
                'table_id': table_id
            })
        except Conflict:
            print(f"- Aggregation table {table_id} already exists")
    
    print(f"\nTable mapping finished ({mapping_mode}): Created external tables for the device/message combinations and new aggregation subfolders, including messages and devicemeta tables.")
    
    # Write error report to GCS if there were any failed Parquet files
    if failed_parquet_files:
        error_report = f"""Script execution time: {execution_time}
Mapping mode: {mapping_mode}

The following Parquet files were invalid, resulting in the corresponding tables not being created:
"""
        for failed_file in failed_parquet_files:
            error_report += f"- {failed_file}\n"
        
        error_report += """
Typical root causes include below:

1) The affected message has a variable length throughout the underlying MDF, resulting in an inconsistent column structure in the decoded Parquet file
2) The DBC has a syntax error for the specific message
3) The MF4 decoder may be outdated or have an unknown error

To help troubleshoot this, you can create a local replication example (incl. the raw MDF/DBC files and the invalid Parquet) and send it to CSS Electronics.
"""
        
        error_blob = output_bucket.blob("bigquery-mapping-errors.txt")
        error_blob.upload_from_string(error_report)
        print(f"\nError report written to gs://{bucket_output_name}/bigquery-mapping-errors.txt")
        print(f"Total failed Parquet files: {len(failed_parquet_files)}")
    
    # Return the response for API consumers
    return {
        'status': 'success',
        'message': 'BigQuery tables mapped successfully',
        'mode': mapping_mode,
        'results': results
    }