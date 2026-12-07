Feature: Log forwarding over TLS
  Alertmanager forwards its logs to a collector over "logging". When the collector
  serves TLS, the logs go over https once alertmanager has the CA that signed it.

  Background:
    Given a collector serving TLS from a CA
    And a new alertmanager

  Scenario: The CA is installed after the logging relation
    Given alertmanager forwards its logs to the collector
    When alertmanager receives the CA
    Then the collector receives alertmanager's logs over https

  Scenario: The CA is installed before the logging relation
    Given alertmanager receives the CA
    When alertmanager forwards its logs to the collector
    Then the collector receives alertmanager's logs over https

  Scenario: The CA rotates its key
    Given alertmanager is forwarding its logs over https
    When the CA rotates its key
    Then the collector receives alertmanager's logs over https
    And alertmanager's workload does not keep restarting

  Scenario: An unrelated configuration change after a rotation
    Given alertmanager is forwarding its logs over https
    And the CA rotates its key
    When alertmanager's configuration is changed 3 times
    Then the collector receives alertmanager's logs over https
    And alertmanager's workload has not restarted because of the changes

  Scenario: The collector turns its TLS off
    Given alertmanager is forwarding its logs over https
    When the collector stops serving TLS
    Then the collector receives alertmanager's logs over http

  Scenario: The collector turns its TLS back on
    Given alertmanager is forwarding its logs over https
    And the collector stopped serving TLS
    When the collector serves TLS again
    Then the collector receives alertmanager's logs over https
