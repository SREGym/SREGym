#!/usr/bin/python

# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0


# Python
# Local
import contextlib
import itertools
import logging
import os
import random
import threading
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

cached_ids = []
first_run = True

# One HTTP/2 connection to product-catalog per pool slot, so concurrent requests are not
# multiplexed onto a single connection.
CATALOG_POOL_SIZE = 32
# Calls each connection makes up front so its flow-control window and the catalog's query
# path are warm before the first real request.
CATALOG_PRIME_CALLS = 300
# A connection is put into rotation once it has answered this many calls in a row within
# CATALOG_READY_LATENCY_MS.
CATALOG_READY_STREAK = 10
CATALOG_READY_LATENCY_MS = 50
CATALOG_CALL_TIMEOUT_S = 2.0


class CatalogPool:
    def __init__(self, addr, size):
        self.stubs = [demo_pb2_grpc.ProductCatalogServiceStub(grpc.insecure_channel(addr)) for _ in range(size)]
        self._next = itertools.cycle(range(size))
        self._lock = threading.Lock()

    def stub(self):
        with self._lock:
            return self.stubs[next(self._next)]

    def prime(self):
        """Bring every connection up to steady-state latency before the server takes traffic."""
        threads = [threading.Thread(target=self._prime_one, args=(s,)) for s in self.stubs]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    @staticmethod
    def _prime_one(stub):
        for _ in range(CATALOG_PRIME_CALLS):
            with contextlib.suppress(grpc.RpcError):
                stub.ListProducts(demo_pb2.Empty(), timeout=CATALOG_CALL_TIMEOUT_S)
        streak = 0
        while streak < CATALOG_READY_STREAK:
            start = time.monotonic()
            try:
                stub.ListProducts(demo_pb2.Empty(), timeout=CATALOG_CALL_TIMEOUT_S)
            except grpc.RpcError:
                streak = 0
                continue
            if (time.monotonic() - start) * 1000 <= CATALOG_READY_LATENCY_MS:
                streak += 1
            else:
                streak = 0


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
    global first_run
    global cached_ids
    with tracer.start_as_current_span("get_product_list") as span:
        max_responses = 5

        # Formulate the list of characters to list of strings
        request_product_ids_str = "".join(request_product_ids)
        request_product_ids = request_product_ids_str.split(",")

        product_catalog_stub = catalog_pool.stub()

        # Feature flag scenario - Cache Leak
        if check_feature_flag("recommendationCacheFailure"):
            span.set_attribute("app.recommendation.cache_enabled", True)
            if random.random() < 0.5 or first_run:
                first_run = False
                span.set_attribute("app.cache_hit", False)
                logger.info("get_product_list: cache miss")
                cat_response = product_catalog_stub.GetProduct(demo_pb2.Empty())
                response_ids = [x.id for x in cat_response.products]
                cached_ids = cached_ids + response_ids
                cached_ids = cached_ids + cached_ids[: len(cached_ids) // 4]
                product_ids = cached_ids
            else:
                span.set_attribute("app.cache_hit", True)
                logger.info("get_product_list: cache hit")
                product_ids = cached_ids
        else:
            span.set_attribute("app.recommendation.cache_enabled", False)
            cat_response = product_catalog_stub.ListProducts(demo_pb2.Empty())
            product_ids = [x.id for x in cat_response.products]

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


def check_feature_flag(flag_name: str):
    # Initialize OpenFeature
    client = api.get_client()
    return client.get_boolean_value("recommendationCacheFailure", False)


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
    catalog_pool = CatalogPool(catalog_addr, CATALOG_POOL_SIZE)
    catalog_pool.prime()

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
