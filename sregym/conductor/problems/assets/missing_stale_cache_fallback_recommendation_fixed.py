#!/usr/bin/python

# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0


# Python
# Local
import logging
import os
import random
import time
from concurrent import futures

import demo_pb2
import demo_pb2_grpc

# Pip
import grpc
from grpc_health.v1 import health_pb2, health_pb2_grpc
from metrics import init_metrics
from openfeature import api
from openfeature.contrib.hook.opentelemetry import TracingHook
from openfeature.contrib.provider.flagd import FlagdProvider
from opentelemetry import metrics, trace
from opentelemetry._logs import set_logger_provider
from opentelemetry.exporter.otlp.proto.grpc._log_exporter import (
    OTLPLogExporter,
)
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import Resource

# Last product list fetched from product-catalog. The catalog changes rarely, so recommendations
# built from product data up to 2 minutes old are acceptable. Older than that is not: prices and
# availability drift, and support would rather see the call fail than answer from a stale catalog.
catalog_ids = []
catalog_fetched_at = 0.0
CATALOG_TIMEOUT_SECONDS = 1.0
# Serve the last good catalog for at most this long while product-catalog is failing.
CATALOG_MAX_AGE_SECONDS = 120


class RecommendationService(demo_pb2_grpc.RecommendationServiceServicer):
    def ListRecommendations(self, request, context):
        prod_list = get_product_list(request.product_ids)
        span = trace.get_current_span()
        span.set_attribute("app.products_recommended.count", len(prod_list))
        logger.info(f"Receive ListRecommendations for product ids:{prod_list}")

        # build and return response
        response = demo_pb2.ListRecommendationsResponse()
        response.product_ids.extend(prod_list)

        # Collect metrics for this service
        rec_svc_metrics["app_recommendations_counter"].add(len(prod_list), {"recommendation.type": "catalog"})

        return response

    def Check(self, request, context):
        return health_pb2.HealthCheckResponse(status=health_pb2.HealthCheckResponse.SERVING)

    def Watch(self, request, context):
        return health_pb2.HealthCheckResponse(status=health_pb2.HealthCheckResponse.UNIMPLEMENTED)


def get_product_list(request_product_ids):
    global catalog_ids, catalog_fetched_at
    with tracer.start_as_current_span("get_product_list") as span:
        max_responses = 5

        # Formulate the list of characters to list of strings
        request_product_ids_str = "".join(request_product_ids)
        request_product_ids = request_product_ids_str.split(",")

        span.set_attribute("app.recommendation.cache_enabled", True)
        try:
            cat_response = product_catalog_stub.ListProducts(demo_pb2.Empty(), timeout=CATALOG_TIMEOUT_SECONDS)
        except grpc.RpcError as err:
            # Healthy path always fetches fresh data. On any upstream error like timeout, refused connection, ...
            # fall back to the last good catalog if it is recent enough.
            age = time.monotonic() - catalog_fetched_at
            if not catalog_ids or age > CATALOG_MAX_AGE_SECONDS:
                raise
            status = err.code().name if hasattr(err, "code") else type(err).__name__
            logger.warning(f"product-catalog call failed ({status}); serving catalog cached {age:.0f}s ago")
            span.set_attribute("app.recommendation.stale_catalog", True)
            product_ids = catalog_ids
        else:
            product_ids = [x.id for x in cat_response.products]
            if catalog_ids and len(catalog_ids) != len(product_ids):
                logger.info(f"Product catalog size changed from {len(catalog_ids)} to {len(product_ids)}")
            catalog_ids = product_ids
            catalog_fetched_at = time.monotonic()

        span.set_attribute("app.products.count", len(product_ids))

        # Create a filtered list of products excluding the products received as input
        filtered_products = list(set(product_ids) - set(request_product_ids))
        num_products = len(filtered_products)
        span.set_attribute("app.filtered_products.count", num_products)
        num_return = min(max_responses, num_products)

        # Sample list of indicies to return
        indices = random.sample(range(num_products), num_return)
        # Fetch product ids from indices
        prod_list = [filtered_products[i] for i in indices]

        span.set_attribute("app.filtered_products.list", prod_list)

        return prod_list


def must_map_env(key: str):
    value = os.environ.get(key)
    if value is None:
        raise Exception(f"{key} environment variable must be set")
    return value


if __name__ == "__main__":
    service_name = must_map_env("OTEL_SERVICE_NAME")
    api.set_provider(FlagdProvider(host=os.environ.get("FLAGD_HOST", "flagd"), port=os.environ.get("FLAGD_PORT", 8013)))
    api.add_hooks([TracingHook()])

    # Initialize Traces and Metrics
    tracer = trace.get_tracer_provider().get_tracer(service_name)
    meter = metrics.get_meter_provider().get_meter(service_name)
    rec_svc_metrics = init_metrics(meter)

    # Initialize Logs
    logger_provider = LoggerProvider(
        resource=Resource.create(
            {
                "service.name": service_name,
            }
        ),
    )
    set_logger_provider(logger_provider)
    log_exporter = OTLPLogExporter(insecure=True)
    logger_provider.add_log_record_processor(BatchLogRecordProcessor(log_exporter))
    handler = LoggingHandler(level=logging.NOTSET, logger_provider=logger_provider)

    # Attach OTLP handler to logger
    logger = logging.getLogger("main")
    logger.addHandler(handler)

    catalog_addr = must_map_env("PRODUCT_CATALOG_ADDR")
    pc_channel = grpc.insecure_channel(catalog_addr)
    product_catalog_stub = demo_pb2_grpc.ProductCatalogServiceStub(pc_channel)

    # Create gRPC server
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=10))

    # Add class to gRPC server
    service = RecommendationService()
    demo_pb2_grpc.add_RecommendationServiceServicer_to_server(service, server)
    health_pb2_grpc.add_HealthServicer_to_server(service, server)

    # Start server
    port = must_map_env("RECOMMENDATION_PORT")
    server.add_insecure_port(f"[::]:{port}")
    server.start()
    logger.info(f"Recommendation service started, listening on port {port}")
    server.wait_for_termination()
