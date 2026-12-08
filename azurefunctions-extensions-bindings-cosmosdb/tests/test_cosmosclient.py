#  Copyright (c) Microsoft Corporation. All rights reserved.
#  Licensed under the MIT License.

import json
import os
import unittest
from enum import Enum
from typing import Optional
from unittest.mock import patch, MagicMock

import pytest
from azure.cosmos import CosmosClient as CosmosClientSdk
from azure.identity import ManagedIdentityCredential, WorkloadIdentityCredential
from azurefunctions.extensions.base import Datum

from azurefunctions.extensions.bindings.cosmosdb import (
    ContainerProxy, CosmosClient, CosmosClientConverter, DatabaseProxy, utils
)


WORKLOAD_IDENTITY_ENV = {
    "AZURE_AUTHORITY_HOST": "https://authority.example.invalid/",
    "AZURE_TENANT_ID": "tenant-id",
    "AZURE_FEDERATED_TOKEN_FILE": "test-token-file",
    "AZURE_CLIENT_ID": "environment-id",
}


# Mock classes for testing
class MockMBD:
    def __init__(self, version: str, source: str, content_type: str, content: str):
        self.version = version
        self.source = source
        self.content_type = content_type
        self.content = content


class MockBindingDirection(Enum):
    IN = 0
    OUT = 1
    INOUT = 2


class MockBinding:
    def __init__(
        self,
        name: str,
        direction: MockBindingDirection,
        data_type=None,
        type: Optional[str] = None,
    ):  # NoQa
        self.type = type
        self.name = name
        self._direction = direction
        self._data_type = data_type
        self._dict = {
            "direction": self._direction,
            "dataType": self._data_type,
            "type": self.type,
        }

    @property
    def data_type(self) -> Optional[int]:
        return self._data_type.value if self._data_type else None

    @property
    def direction(self) -> int:
        return self._direction.value


class MockParamTypeInfo:
    def __init__(self, binding_name: str, pytype: type):
        self.binding_name = binding_name
        self.pytype = pytype


class MockFunction:
    def __init__(self, bindings: MockBinding):
        self._bindings = bindings


@pytest.fixture
def sdk_mocks():
    with patch.object(utils, "CosmosClientSdk") as sdk:
        with patch.object(utils, "DefaultAzureCredential") as default_credential:
            with patch.object(utils, "ManagedIdentityCredential") as identity:
                yield sdk, default_credential, identity


@pytest.fixture
def workload_endpoint_env():
    return {
        **WORKLOAD_IDENTITY_ENV,
        "BindingConnection__accountEndpoint": "https://example.documents.azure.com/",
    }


@pytest.fixture
def workload_sdk_mocks():
    with patch.object(utils, "CosmosClientSdk") as sdk:
        with patch.object(
            WorkloadIdentityCredential, "__init__", autospec=True, return_value=None
        ) as workload_credential:
            yield sdk, workload_credential


def connection_datum(preferred_locations=None):
    binding_data = MockMBD(
        version="1.0",
        source="CosmosDB",
        content_type="application/json",
        content=json.dumps({
            "DatabaseName": "test-db",
            "ContainerName": "test-items",
            "Connection": "BindingConnection",
            "PreferredLocations": preferred_locations,
        }),
    )
    return Datum(value=binding_data, type="model_binding_data")


@pytest.mark.parametrize(
    "pytype", [CosmosClient, DatabaseProxy, ContainerProxy]
)
@pytest.mark.parametrize(
    "preferred_locations, expected_locations",
    [(None, []), ("", []), (" West US, East US ", ["West US", "East US"])],
)
@pytest.mark.parametrize(
    "settings, identity_args",
    [
        pytest.param({"clientId": "client-id"},
                     {"client_id": "client-id"}, id="client-id"),
        pytest.param({"credential": "managedidentity", "clientId": "client-id"},
                     {"client_id": "client-id"},
                     id="client-id-with-credential"),
        pytest.param({"credential": "managedidentity"}, {},
                     id="system-assigned-identity"),
        pytest.param({"managedIdentityResourceId": "resource-id"},
                     {"identity_config": {"resource_id": "resource-id"}},
                     id="identity-resource-id"),
        pytest.param({"credential": "managedidentity",
                      "managedIdentityResourceId": "resource-id"},
                     {"identity_config": {"resource_id": "resource-id"}},
                     id="resource-id-with-credential"),
        pytest.param({}, None, id="endpoint-only"),
    ],
)
def test_endpoint_credentials_and_preferred_locations(
    sdk_mocks, pytype, settings, identity_args, preferred_locations, expected_locations
):
    sdk, default_credential, identity = sdk_mocks
    endpoint = "https://example.documents.azure.com/"
    env = {
        "BindingConnection__accountEndpoint": endpoint,
        "OtherConnection__clientId": "other-client-id",
        **{f"BindingConnection__{key}": value for key, value in settings.items()},
    }
    with patch.dict(os.environ, env, clear=True):
        result = CosmosClientConverter.decode(
            connection_datum(preferred_locations), trigger_metadata=None, pytype=pytype
        )

    if identity_args is None:
        default_credential.assert_called_once_with()
        identity.assert_not_called()
        credential = default_credential.return_value
    else:
        identity.assert_called_once_with(**identity_args)
        default_credential.assert_not_called()
        credential = identity.return_value

    sdk.assert_called_once_with(
        url=endpoint, credential=credential, preferred_locations=expected_locations
    )
    assert sdk.call_args.kwargs["credential"] is credential
    sdk.from_connection_string.assert_not_called()

    client = sdk.return_value
    database = client.get_database_client
    container = database.return_value.get_container_client
    if pytype is CosmosClient:
        assert result is client
        database.assert_not_called()
    else:
        database.assert_called_once_with("test-db")
        if pytype is DatabaseProxy:
            assert result is database.return_value
            container.assert_not_called()
        else:
            container.assert_called_once_with("test-items")
            assert result is container.return_value


@pytest.mark.parametrize("pytype", [CosmosClient, DatabaseProxy, ContainerProxy])
def test_endpoint_rejects_both_identity_selectors(sdk_mocks, pytype):
    sdk, default_credential, identity = sdk_mocks
    env = {
        "BindingConnection__accountEndpoint": "https://example.documents.azure.com/",
        "BindingConnection__clientId": "client-id",
        "BindingConnection__managedIdentityResourceId": "resource-id",
    }
    with patch.dict(os.environ, env, clear=True):
        with pytest.raises(ValueError, match="clientId.*managedIdentityResourceId"):
            CosmosClientConverter.decode(
                connection_datum(), trigger_metadata=None, pytype=pytype
            )

    default_credential.assert_not_called()
    identity.assert_not_called()
    sdk.assert_not_called()
    sdk.from_connection_string.assert_not_called()


@pytest.mark.parametrize("pytype", [CosmosClient, DatabaseProxy, ContainerProxy])
@pytest.mark.parametrize(
    "settings",
    [
        pytest.param(
            {"BindingConnection__managedIdentityResourceId": "resource-id"},
            id="resource-id",
        ),
        pytest.param(
            {
                "BindingConnection__credential": "managedidentity",
                "BindingConnection__managedIdentityResourceId": "resource-id",
            },
            id="resource-id-with-credential",
        ),
        pytest.param(
            {"BindingConnection__credential": "managedidentity"},
            id="system-assigned",
        ),
        pytest.param(
            {
                "BindingConnection__credential": "managedidentity",
                "IDENTITY_ENDPOINT": "",
                "MSI_ENDPOINT": "",
            },
            id="empty-host-endpoints",
        ),
    ],
)
def test_workload_identity_rejects_incompatible_settings(
    workload_endpoint_env, workload_sdk_mocks, pytype, settings
):
    sdk, workload_credential = workload_sdk_mocks

    with patch.dict(os.environ, {**workload_endpoint_env, **settings}, clear=True):
        with pytest.raises(
            ValueError, match="workload identity.*BindingConnection__clientId"
        ):
            CosmosClientConverter.decode(
                connection_datum(), trigger_metadata=None, pytype=pytype
            )

    workload_credential.assert_not_called()
    sdk.assert_not_called()


def test_workload_identity_uses_configured_client_id(
    workload_endpoint_env, workload_sdk_mocks
):
    sdk, workload_credential = workload_sdk_mocks
    env = {
        **workload_endpoint_env,
        "BindingConnection__credential": "managedidentity",
        "BindingConnection__clientId": "requested-id",
    }
    with patch.dict(os.environ, env, clear=True):
        result = CosmosClientConverter.decode(
            connection_datum(), trigger_metadata=None, pytype=CosmosClient
        )

    workload_credential.assert_called_once()
    assert workload_credential.call_args.kwargs["client_id"] == "requested-id"
    assert isinstance(sdk.call_args.kwargs["credential"], ManagedIdentityCredential)
    assert result is sdk.return_value


@pytest.mark.parametrize(
    "settings",
    [
        pytest.param(
            {
                "IDENTITY_ENDPOINT": "http://identity.example.invalid/",
                "IDENTITY_HEADER": "test-header",
                "BindingConnection__managedIdentityResourceId": (
                    "/subscriptions/00000000-0000-0000-0000-000000000000"
                    "/resourceGroups/test/providers/Microsoft.ManagedIdentity"
                    "/userAssignedIdentities/test"
                ),
            },
            id="identity-endpoint",
        ),
        pytest.param(
            {"MSI_ENDPOINT": "http://identity.example.invalid/"},
            id="msi-endpoint",
        ),
        pytest.param({"AZURE_AUTHORITY_HOST": ""}, id="missing-authority-host"),
        pytest.param({"AZURE_TENANT_ID": ""}, id="missing-tenant-id"),
        pytest.param({"AZURE_FEDERATED_TOKEN_FILE": ""}, id="missing-token-file"),
    ],
)
def test_workload_identity_settings_allow_other_managed_identity_routes(
    workload_endpoint_env, workload_sdk_mocks, settings
):
    sdk, workload_credential = workload_sdk_mocks
    env = {
        **workload_endpoint_env,
        "BindingConnection__credential": "managedidentity",
        **settings,
    }
    with patch.dict(os.environ, env, clear=True):
        result = CosmosClientConverter.decode(
            connection_datum(), trigger_metadata=None, pytype=CosmosClient
        )

    workload_credential.assert_not_called()
    assert isinstance(sdk.call_args.kwargs["credential"], ManagedIdentityCredential)
    assert result is sdk.return_value


def test_workload_identity_env_preserves_endpoint_only_default(
    workload_endpoint_env, sdk_mocks
):
    sdk, default_credential, identity = sdk_mocks

    with patch.dict(os.environ, workload_endpoint_env, clear=True):
        CosmosClientConverter.decode(
            connection_datum(), trigger_metadata=None, pytype=CosmosClient
        )

    default_credential.assert_called_once_with()
    identity.assert_not_called()
    assert sdk.call_args.kwargs["credential"] is default_credential.return_value


@pytest.mark.parametrize("pytype", [CosmosClient, DatabaseProxy, ContainerProxy])
@pytest.mark.parametrize(
    "preferred_locations, expected_locations",
    [(None, []), ("", []), (" West US, East US ", ["West US", "East US"])],
)
def test_connection_string_ignores_identity_selectors(
    sdk_mocks, pytype, preferred_locations, expected_locations
):
    sdk, default_credential, identity = sdk_mocks
    connection_string = "AccountEndpoint=https://example.documents.azure.com/;"
    env = {
        **WORKLOAD_IDENTITY_ENV,
        "BindingConnection": connection_string,
        "BindingConnection__credential": "managedidentity",
        "BindingConnection__clientId": "client-id",
        "BindingConnection__managedIdentityResourceId": "resource-id",
    }
    with patch.dict(os.environ, env, clear=True):
        CosmosClientConverter.decode(
            connection_datum(preferred_locations), trigger_metadata=None, pytype=pytype
        )

    sdk.from_connection_string.assert_called_once_with(
        connection_string, preferred_locations=expected_locations
    )
    sdk.assert_not_called()
    identity.assert_not_called()
    default_credential.assert_not_called()


class TestCosmosClient(unittest.TestCase):
    def test_input_type(self):
        check_input_type = CosmosClientConverter.check_input_type_annotation
        self.assertTrue(check_input_type(CosmosClient))
        self.assertFalse(check_input_type(str))
        self.assertFalse(check_input_type(bytes))
        self.assertFalse(check_input_type(bytearray))

    def test_input_none(self):
        result = CosmosClientConverter.decode(
            data=None, trigger_metadata=None, pytype=CosmosClient
        )
        self.assertIsNone(result)

        datum: Datum = Datum(value=b"string_content", type=None)
        result = CosmosClientConverter.decode(
            data=datum, trigger_metadata=None, pytype=CosmosClient
        )
        self.assertIsNone(result)

    def test_input_incorrect_type(self):
        datum: Datum = Datum(value=b"string_content", type="bytearray")
        with self.assertRaises(ValueError):
            CosmosClientConverter.decode(
                data=datum, trigger_metadata=None, pytype=CosmosClient
            )

    def test_input_empty(self):
        datum: Datum = Datum(value={}, type="model_binding_data")
        with self.assertRaises(ValueError):
            CosmosClientConverter.decode(
                data=datum, trigger_metadata=None, pytype=CosmosClient
            )

    @patch('azurefunctions.extensions.bindings.cosmosdb.utils.CosmosClientSdk')
    def test_input_populated(self, mock_cosmos_sdk):
        # Setup mock
        mock_client_instance = MagicMock(spec=CosmosClientSdk)
        mock_cosmos_sdk.from_connection_string.return_value = mock_client_instance
        mock_cosmos_sdk.return_value = mock_client_instance

        content = {
            "DatabaseName": "test-db",
            "ContainerName": "test-items",
            "Connection": "CosmosDBConnection"
        }

        sample_mbd = MockMBD(
            version="1.0",
            source="CosmosDB",
            content_type="application/json",
            content=json.dumps(content),
        )

        datum: Datum = Datum(value=sample_mbd, type="model_binding_data")
        result: CosmosClient = CosmosClientConverter.decode(
            data=datum, trigger_metadata=None, pytype=CosmosClient
        )

        self.assertIsNotNone(result)
        self.assertIsInstance(result, CosmosClientSdk)

        sdk_result = CosmosClient(data=datum.value).get_sdk_type()

        self.assertIsNotNone(sdk_result)
        self.assertIsInstance(sdk_result, CosmosClientSdk)

    def test_invalid_input_populated(self):
        content = {
            "DatabaseName": "test-db",
            "ContainerName": "test-items",
            "Connection": "NotARealConnectionString",
        }

        sample_mbd = MockMBD(
            version="1.0",
            source="CosmosDB",
            content_type="application/json",
            content=json.dumps(content),
        )

        with self.assertRaises(ValueError) as e:
            datum: Datum = Datum(value=sample_mbd, type="model_binding_data")
            CosmosClientConverter.decode(
                data=datum, trigger_metadata=None, pytype=CosmosClient
            )
        self.assertEqual(
            e.exception.args[0],
            "Cosmos DB connection string NotARealConnectionString does not exist. "
            "Please make sure that it is a defined App Setting.",
        )

    def test_none_input_populated(self):
        content = {
            "DatabaseName": "test-db",
            "ContainerName": "test-items",
            "Connection": None,
        }

        sample_mbd = MockMBD(
            version="1.0",
            source="CosmosDB",
            content_type="application/json",
            content=json.dumps(content),
        )

        with self.assertRaises(ValueError) as e:
            datum: Datum = Datum(value=sample_mbd, type="model_binding_data")
            CosmosClientConverter.decode(
                data=datum, trigger_metadata=None, pytype=CosmosClient
            )
        self.assertEqual(
            e.exception.args[0],
            "Cosmos DB connection string cannot be None. "
            "Please provide a connection string or account endpoint.",
        )

    @patch('azurefunctions.extensions.bindings.cosmosdb.utils.CosmosClientSdk')
    @patch('azurefunctions.extensions.bindings.cosmosdb.utils.DefaultAzureCredential')
    def test_input_populated_managed_identity_input(self, mock_credential,
                                                    mock_cosmos_sdk):
        # Setup mock
        mock_client_instance = MagicMock(spec=CosmosClientSdk)
        mock_cosmos_sdk.return_value = mock_client_instance
        mock_credential.return_value = MagicMock()

        content = {
            "DatabaseName": "test-db",
            "ContainerName": "test-items",
            "Connection": "input",
        }

        sample_mbd = MockMBD(
            version="1.0",
            source="CosmosDB",
            content_type="application/json",
            content=json.dumps(content),
        )

        datum: Datum = Datum(value=sample_mbd, type="model_binding_data")
        result: CosmosClient = CosmosClientConverter.decode(
            data=datum, trigger_metadata=None, pytype=CosmosClient
        )

        self.assertIsNotNone(result)
        self.assertIsInstance(result, CosmosClientSdk)

        sdk_result = CosmosClient(data=datum.value).get_sdk_type()

        self.assertIsNotNone(sdk_result)
        self.assertIsInstance(sdk_result, CosmosClientSdk)

    def test_input_invalid_pytype(self):
        content = {
            "DatabaseName": "test-db",
            "ContainerName": "test-items",
            "Connection": "CosmosDBConnection",
        }

        sample_mbd = MockMBD(
            version="1.0",
            source="CosmosDB",
            content_type="application/json",
            content=json.dumps(content),
        )

        datum: Datum = Datum(value=sample_mbd, type="model_binding_data")
        result: CosmosClient = CosmosClientConverter.decode(
            data=datum, trigger_metadata=None, pytype="str"
        )

        self.assertIsNone(result)

    def test_cosmos_client_invalid_creation(self):
        # Create test binding
        mock_cosmos = MockBinding(
            name="cosmosDB", direction=MockBindingDirection.IN, data_type=None,
            type="cosmosDB"
        )

        # Create test input_types dict
        mock_input_types = {
            "cosmosDB": MockParamTypeInfo(binding_name="cosmosDB", pytype=bytes)
        }

        # Create test indexed_function
        mock_indexed_functions = MockFunction(bindings=[mock_cosmos])

        dict_repr, logs = CosmosClientConverter.get_raw_bindings(
            mock_indexed_functions, mock_input_types
        )

        self.assertEqual(
            dict_repr,
            [
                '{"direction": "MockBindingDirection.IN", '
                '"type": "cosmosDB", '
                '"properties": '
                '{"SupportsDeferredBinding": false}}'
            ],
        )

        self.assertEqual(logs, {"cosmosDB": {bytes: "False"}})

    def test_cosmos_client_valid_creation(self):
        # Create test binding
        mock_cosmos = MockBinding(
            name="client",
            direction=MockBindingDirection.IN,
            data_type=None,
            type="cosmosDB",
        )

        # Create test input_types dict
        mock_input_types = {
            "client": MockParamTypeInfo(binding_name="cosmosDB", pytype=CosmosClient)
        }

        # Create test indexed_function
        mock_indexed_functions = MockFunction(bindings=[mock_cosmos])

        dict_repr, logs = CosmosClientConverter.get_raw_bindings(
            mock_indexed_functions, mock_input_types
        )

        self.assertEqual(
            dict_repr,
            [
                '{"direction": "MockBindingDirection.IN", '
                '"type": "cosmosDB", '
                '"properties": '
                '{"SupportsDeferredBinding": true}}'
            ],
        )

        self.assertEqual(logs, {"client": {CosmosClient: "True"}})
